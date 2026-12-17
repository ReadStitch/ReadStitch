import base64
import concurrent.futures
import ctypes
import ctypes.wintypes as wt
import io
import json
import logging
import os
import re
import time
import urllib.error
import urllib.request

import requests
from requests.adapters import HTTPAdapter

from selenium.common.exceptions import TimeoutException
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait

from core.utils.uc_manager import get_uc_driver
from ..base_scraper import BaseScraper

logger = logging.getLogger(__name__)


# ── Native Windows BCrypt AES-GCM (zero external dependencies) ────────────────
class _BCRYPT_AUTHENTICATED_CIPHER_MODE_INFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wt.ULONG),
        ("dwInfoVersion", wt.ULONG),
        ("pbNonce", ctypes.c_void_p),
        ("cbNonce", wt.ULONG),
        ("pbAuthData", ctypes.c_void_p),
        ("cbAuthData", wt.ULONG),
        ("pbTag", ctypes.c_void_p),
        ("cbTag", wt.ULONG),
        ("pbMacContext", ctypes.c_void_p),
        ("cbMacContext", wt.ULONG),
        ("cbAAD", wt.ULONG),
        ("cbData", ctypes.c_ulonglong),
        ("dwFlags", wt.ULONG),
    ]


def _aes_gcm_decrypt(key: bytes, nonce: bytes, ciphertext: bytes, tag: bytes) -> bytes:
    """Decrypt AES-GCM using Windows BCrypt (or cryptography/pycryptodome fallback)."""
    if os.name == "nt":
        bcrypt = ctypes.WinDLL("bcrypt.dll")
        h_alg = ctypes.c_void_p()
        status = bcrypt.BCryptOpenAlgorithmProvider(
            ctypes.byref(h_alg), ctypes.c_wchar_p("AES"), None, 0
        )
        if status != 0:
            raise RuntimeError(f"BCryptOpenAlgorithmProvider falhou: 0x{status & 0xffffffff:x}")
        try:
            mode = ctypes.create_unicode_buffer("ChainingModeGCM")
            status = bcrypt.BCryptSetProperty(
                h_alg,
                ctypes.c_wchar_p("ChainingMode"),
                ctypes.cast(mode, ctypes.c_void_p),
                ctypes.sizeof(mode),
                0,
            )
            if status != 0:
                raise RuntimeError(f"BCryptSetProperty falhou: 0x{status & 0xffffffff:x}")

            h_key = ctypes.c_void_p()
            key_buf = (ctypes.c_ubyte * len(key)).from_buffer_copy(key)
            status = bcrypt.BCryptGenerateSymmetricKey(
                h_alg, ctypes.byref(h_key), None, 0, key_buf, len(key), 0
            )
            if status != 0:
                raise RuntimeError(f"BCryptGenerateSymmetricKey falhou: 0x{status & 0xffffffff:x}")
            try:
                nonce_buf = (ctypes.c_ubyte * len(nonce)).from_buffer_copy(nonce)
                tag_buf = (ctypes.c_ubyte * len(tag)).from_buffer_copy(tag)
                ct_buf = (ctypes.c_ubyte * len(ciphertext)).from_buffer_copy(ciphertext)
                pt_buf = (ctypes.c_ubyte * len(ciphertext))()

                auth_info = _BCRYPT_AUTHENTICATED_CIPHER_MODE_INFO()
                auth_info.cbSize = ctypes.sizeof(_BCRYPT_AUTHENTICATED_CIPHER_MODE_INFO)
                auth_info.dwInfoVersion = 1
                auth_info.pbNonce = ctypes.addressof(nonce_buf)
                auth_info.cbNonce = len(nonce)
                auth_info.pbTag = ctypes.addressof(tag_buf)
                auth_info.cbTag = len(tag)

                out_len = wt.ULONG(0)
                status = bcrypt.BCryptDecrypt(
                    h_key,
                    ct_buf,
                    len(ciphertext),
                    ctypes.byref(auth_info),
                    None,
                    0,
                    pt_buf,
                    len(ciphertext),
                    ctypes.byref(out_len),
                    0,
                )
                if status != 0:
                    raise RuntimeError(f"BCryptDecrypt falhou: 0x{status & 0xffffffff:x}")
                return bytes(pt_buf[: out_len.value])
            finally:
                bcrypt.BCryptDestroyKey(h_key)
        finally:
            bcrypt.BCryptCloseAlgorithmProvider(h_alg, 0)

    # Non-Windows fallback
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        return AESGCM(key).decrypt(nonce, ciphertext + tag, None)
    except ImportError:
        from Crypto.Cipher import AES
        cipher = AES.new(key, AES.MODE_GCM, nonce=nonce)
        return cipher.decrypt_and_verify(ciphertext, tag)


def _decode_kakao_key(decrypt_key: str) -> bytes:
    padded = decrypt_key.replace("-", "+").replace("_", "/")
    padded += "=" * (-len(padded) % 4)
    return base64.b64decode(padded)


class KakaoScraper(BaseScraper):
    def __init__(self):
        super().__init__()
        self.credentials = None
        self.headers.update({
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
            "Referer": "https://page.kakao.com/",
            "Origin": "https://page.kakao.com",
        })
        self._cookies_file = os.path.abspath(
            os.path.join(os.path.dirname(__file__), "..", "..", "..", "kakao_cookies.json")
        )

    def _get_cookie_header(self) -> str:
        """Lê o header Cookie a partir de kakao_cookies.json (se existir)."""
        if not os.path.exists(self._cookies_file):
            return ""
        try:
            with open(self._cookies_file, "r", encoding="utf-8") as f:
                cookies = json.load(f)
            return "; ".join(f"{c['name']}={c['value']}" for c in cookies if c.get("name"))
        except Exception:
            return ""

    def _save_cookies(self, driver) -> None:
        """Persiste cookies de sessão do KakaoPage (ex.: _kpwtkn / _kawlt)."""
        try:
            if "page.kakao.com" not in (driver.current_url or ""):
                return
            cookies = driver.get_cookies()
            if cookies and any(c.get("name") == "_kpwtkn" for c in cookies):
                with open(self._cookies_file, "w", encoding="utf-8") as f:
                    json.dump(cookies, f, ensure_ascii=False)
                logger.info("[KakaoPage] Cookies de sessão salvos.")
        except Exception as e:
            logger.debug(f"[KakaoPage] Não foi possível salvar cookies: {e}")

    def _restore_cookies(self, driver) -> bool:
        """Restaura cookies de sessão salvos no navegador."""
        if not os.path.exists(self._cookies_file):
            return False
        try:
            with open(self._cookies_file, "r", encoding="utf-8") as f:
                cookies = json.load(f)
            if not cookies:
                return False
            if "page.kakao.com" not in (driver.current_url or ""):
                driver.get("https://page.kakao.com/")
                time.sleep(1.5)
            added = 0
            for c in cookies:
                cookie_dict = {
                    "name": c.get("name"),
                    "value": c.get("value"),
                    "path": c.get("path", "/"),
                }
                domain = c.get("domain")
                if domain and "kakao.com" in domain:
                    cookie_dict["domain"] = domain
                if c.get("secure"):
                    cookie_dict["secure"] = True
                if c.get("httpOnly"):
                    cookie_dict["httpOnly"] = True
                if c.get("expiry"):
                    cookie_dict["expiry"] = int(c["expiry"])
                try:
                    driver.add_cookie(cookie_dict)
                    added += 1
                except Exception:
                    pass
            return added > 0
        except Exception as e:
            logger.debug(f"[KakaoPage] Não foi possível restaurar cookies: {e}")
            return False

    def get_chapter_groups(self, series_url, progress_callback=None):
        return {"Padrão": self.get_chapters(series_url, progress_callback=progress_callback)}

    def _get_credentials(self):
        email, password = "", ""
        if hasattr(self, "credentials") and self.credentials:
            email, password = self.credentials
        if not email or not password:
            try:
                from core.services.settings_handler import SettingsHandler
                settings = SettingsHandler()
                email = email or settings.load("kakao_email") or ""
                password = password or settings.load("kakao_password") or ""
            except Exception:
                pass
        return (email or "").strip(), (password or "").strip()

    def _is_logged_in(self, driver) -> bool:
        try:
            cookies = {c.get("name"): c.get("value") for c in driver.get_cookies()}
            if cookies.get("_kpwtkn"):
                body = driver.execute_script("return (document.body && document.body.innerText) || '';") or ""
                if "서비스 로그인 후" not in body and "로그인이 필요합니다" not in body:
                    return True
        except Exception:
            pass
        return False

    def _find_login_button(self, driver):
        xpaths = [
            '//div[@role="dialog"]//button[contains(., "로그인 하기")]',
            '//main//button[normalize-space()="로그인"]',
            '//button[normalize-space()="로그인"]',
            '//button[contains(., "로그인 하기")]',
        ]
        for xp in xpaths:
            btns = driver.find_elements(By.XPATH, xp)
            if btns:
                return btns[-1]
        return None

    def _handle_simple_login(self, driver, email: str) -> bool:
        curr = driver.current_url or ""
        if "/login/simple" not in curr and "simpleLogin" not in curr:
            return False

        clicked = driver.execute_script(
            """
            const email = (arguments[0] || '').toLowerCase();
            const candidates = Array.from(document.querySelectorAll('a, button, li'));
            if (email) {
                for (const el of candidates) {
                    const t = (el.innerText || '').toLowerCase();
                    if (t.includes(email) && !t.includes('delete') && !t.includes('삭제')) {
                        el.click();
                        return true;
                    }
                }
            }
            const first = document.querySelector(
                'ul.list_account button, ul.list_account a, .item_account button, .item_account a'
            );
            if (first) {
                first.click();
                return true;
            }
            return false;
            """,
            email,
        )
        if clicked:
            logger.info("[KakaoPage] Conta salva selecionada no Simple Login.")
            start = time.time()
            while time.time() - start < 20:
                c = driver.current_url or ""
                if "accounts.kakao.com" not in c and "kauth.kakao.com" not in c:
                    return True
                time.sleep(0.5)
        return False

    def _fill_login_form(self, driver, progress_callback=None) -> bool:
        email, password = self._get_credentials()

        if self._handle_simple_login(driver, email):
            return True

        if not email or not password:
            logger.warning("Credenciais do KakaoPage não configuradas.")
            return False

        try:
            driver.set_window_position(0, 0)
            driver.set_window_size(1280, 900)
        except Exception:
            pass

        try:
            WebDriverWait(driver, 15).until(
                lambda d: (
                    "/login/simple" in (d.current_url or "")
                    or "simpleLogin" in (d.current_url or "")
                    or len(d.find_elements(By.NAME, "loginId")) > 0
                )
            )
        except TimeoutException:
            return "accounts.kakao.com" not in (driver.current_url or "")

        if self._handle_simple_login(driver, email):
            return True

        try:
            id_input = driver.find_element(By.NAME, "loginId")
            pw_input = driver.find_element(By.NAME, "password")
            id_input.clear()
            id_input.send_keys(email)
            pw_input.clear()
            pw_input.send_keys(password)

            for selector in ("input[name='saveSignedIn']", "input#staySignedIn"):
                try:
                    cbs = driver.find_elements(By.CSS_SELECTOR, selector)
                    if cbs and not cbs[0].is_selected():
                        driver.execute_script("arguments[0].click();", cbs[0])
                        break
                except Exception:
                    pass

            submit_btns = driver.find_elements(
                By.CSS_SELECTOR, "button.btn_g.highlight.submit, button[type='submit']"
            )
            if submit_btns:
                submit_btns[0].click()

            start_wait = time.time()
            warned_captcha = False
            while time.time() - start_wait < 90:
                curr = driver.current_url or ""
                if "accounts.kakao.com" not in curr and "kauth.kakao.com" not in curr:
                    return True
                if not warned_captcha and time.time() - start_wait > 5:
                    warned_captcha = True
                    if progress_callback:
                        progress_callback("Aguardando conclusão do login/verificação do Kakao na janela aberta...")
                time.sleep(1)

            return "accounts.kakao.com" not in (driver.current_url or "")
        except Exception as e:
            logger.error(f"Erro ao preencher form de login do Kakao: {e}")
            return False

    def _do_login(self, driver, progress_callback=None) -> bool:
        try:
            if progress_callback:
                progress_callback("Verificando autenticação no KakaoPage...")

            driver.get("https://page.kakao.com/account/info/")
            time.sleep(2)
            if not self._is_logged_in(driver):
                if self._restore_cookies(driver):
                    driver.get("https://page.kakao.com/account/info/")
                    time.sleep(2.5)

            body = driver.execute_script("return (document.body && document.body.innerText) || '';") or ""
            if "서비스 로그인 후" not in body and self._is_logged_in(driver):
                self._save_cookies(driver)
                if progress_callback:
                    progress_callback("Já está autenticado no KakaoPage!")
                return True

            login_btn = self._find_login_button(driver)
            if login_btn:
                driver.execute_script("arguments[0].click();", login_btn)
                time.sleep(3)
                if "accounts.kakao.com" in driver.current_url or "kauth.kakao.com" in driver.current_url:
                    ok = self._fill_login_form(driver, progress_callback=progress_callback)
                    time.sleep(3)
                    if ok:
                        self._save_cookies(driver)
                        if progress_callback:
                            progress_callback("Login no KakaoPage efetuado com sucesso!")
                        return True
                    if progress_callback:
                        progress_callback("Falha no login (verificação/CAPTCHA ou credenciais inválidas).")
                    return False

            return self._is_logged_in(driver)
        except Exception as e:
            logger.error(f"Erro no login Kakao: {e}")
            return False

    def _ensure_browser_login(self) -> bool:
        """Abre o navegador apenas quando necessário para renovar kakao_cookies.json."""
        profile_dir = os.path.abspath(
            os.path.join(os.path.dirname(__file__), "..", "..", "..", "kakao_profile_uc")
        )
        driver = get_uc_driver(
            profile_dir=profile_dir,
            extra_args=["--disable-web-security", "--disable-blink-features=AutomationControlled"],
        )
        return self._do_login(driver)

    @staticmethod
    def _extract_viewer_ids(chapter_url: str) -> tuple[str, str]:
        m = re.search(r"/content/(\d+)/viewer/(\d+)", chapter_url)
        if not m:
            raise ValueError(f"URL do visualizador KakaoPage inválida: {chapter_url}")
        return m.group(1), m.group(2)

    def _fetch_viewer_files(self, series_id: str, product_id: str) -> tuple[int, list[dict], str]:
        """Consulta a API oficial bff-page.kakao.com/api/gateway/api/v1/viewer/data."""
        api_url = (
            f"https://bff-page.kakao.com/api/gateway/api/v1/viewer/data"
            f"?series_id={series_id}&product_id={product_id}"
        )
        headers = dict(self.headers)
        headers["Referer"] = f"https://page.kakao.com/content/{series_id}/viewer/{product_id}/"
        cookie_hdr = self._get_cookie_header()
        if cookie_hdr:
            headers["Cookie"] = cookie_hdr

        req = urllib.request.Request(api_url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="ignore"))
                files = (
                    (data.get("viewer_data") or {})
                    .get("imageDownloadData", {})
                    .get("files")
                    or []
                )
                files = sorted(files, key=lambda f: f.get("no", 0))
                return resp.status, files, ""
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="ignore")
            return e.code, [], err_body[:300]

    def get_chapters(self, series_url, progress_callback=None):
        if not series_url.startswith("http"):
            series_url = "https://" + series_url

        if "viewer=" in series_url or "/viewer/" in series_url:
            return [series_url]

        chapters = []
        profile_dir = os.path.abspath(
            os.path.join(os.path.dirname(__file__), "..", "..", "..", "kakao_profile_uc")
        )

        driver = get_uc_driver(
            profile_dir=profile_dir,
            extra_args=["--disable-web-security", "--disable-blink-features=AutomationControlled"],
        )

        self._do_login(driver, progress_callback)

        if progress_callback:
            progress_callback("Acessando a página da obra...")
        try:
            driver.get(series_url)
            time.sleep(3)
        except Exception:
            pass

        max_clicks = 60
        clicks = 0
        empty_reads = 0
        last_chaps_count = 0
        stuck_count = 0

        while clicks < max_clicks:
            driver.execute_script("window.scrollTo(0, document.body.scrollHeight);")
            time.sleep(0.5)

            curr_chaps = driver.execute_script(
                "return document.querySelectorAll('li.list-child-item').length"
            )
            if progress_callback:
                progress_callback(
                    f"Rolando a página... {curr_chaps} capítulos encontrados (Clique {clicks}/{max_clicks})"
                )

            if curr_chaps == last_chaps_count:
                stuck_count += 1
                if stuck_count >= 5:
                    break
            else:
                stuck_count = 0
                last_chaps_count = curr_chaps

            btns = driver.find_elements(By.CSS_SELECTOR, "img[alt='아래 화살표']")
            if btns:
                empty_reads = 0
                try:
                    parent = driver.execute_script("return arguments[0].parentElement;", btns[0])
                    if parent:
                        driver.execute_script("arguments[0].click();", parent)
                        time.sleep(0.5)
                        clicks += 1
                        continue
                except Exception:
                    pass
            else:
                empty_reads += 1
                if empty_reads >= 5:
                    break
                time.sleep(1)
                continue

            break

        if progress_callback:
            progress_callback("Extraindo links dos capítulos carregados...")

        links = driver.execute_script("""
            let items = document.querySelectorAll("li.list-child-item");
            return Array.from(items).map(li => {
                let text = li.innerText.replace(/\\n/g, ' ');
                let a = li.querySelector("a[href*='/viewer/']");
                let url = a ? a.href : '';
                return {text: text, url: url};
            }).filter(x => x.url !== '');
        """)

        for item in links:
            url = item["url"]
            if not url.startswith("http"):
                url = f"https://page.kakao.com{url}"

            text = item["text"]
            num_match = re.search(r"(\d+(?:\.\d+)?)\s*화", text)
            if not num_match:
                num_match = re.search(r"(\d+(?:\.\d+)?)", text)

            if num_match:
                if "?" in url:
                    url = f"{url}&chapter={num_match.group(1)}"
                else:
                    url = f"{url}?chapter={num_match.group(1)}"

            base_url = url.split("?chapter=")[0].split("&chapter=")[0]
            if not any(base_url in existing_url for existing_url in chapters):
                chapters.append(url)

        if not chapters:
            raise Exception(
                "Não foi possível carregar a lista de capítulos. Verifique se a URL está correta ou forneça o link direto do visualizador."
            )

        chapters.reverse()
        return chapters

    def get_chapter_images(self, chapter_url):
        """Retorna lista de dicts {secureUrl, decryptKey, no} via API oficial do KakaoPage."""
        series_id, product_id = self._extract_viewer_ids(chapter_url)

        status, files, err = self._fetch_viewer_files(series_id, product_id)

        # Se falhou (sem sessão ou cookie expirado), autentica via navegador e tenta novamente
        if not files:
            logger.info(
                f"[KakaoPage] API retornou status={status} sem arquivos; renovando login no navegador..."
            )
            if self._ensure_browser_login():
                status, files, err = self._fetch_viewer_files(series_id, product_id)

        if not files:
            if status in (401, 403):
                raise Exception(
                    "Capítulo bloqueado/pago ou sessão expirada no KakaoPage. "
                    "Verifique o login e se o capítulo já está desbloqueado na sua conta."
                )
            raise Exception(
                f"Não foi possível obter as imagens do capítulo no KakaoPage (HTTP {status}). "
                f"Verifique se o capítulo está desbloqueado na conta. {err}"
            )

        logger.info(f"[KakaoPage] {len(files)} páginas obtidas via API para product_id={product_id}.")
        return files

    def download_chapter(self, chapter_url, output_dir, chapter_name, max_workers=12):
        """Baixa e descriptografa (AES-128-GCM) todas as páginas em paralelo com keep-alive."""
        target_dir = os.path.join(output_dir, chapter_name)
        os.makedirs(target_dir, exist_ok=True)

        files = self.get_chapter_images(chapter_url)
        if not files:
            return 0

        cookie_hdr = self._get_cookie_header()
        dl_headers = dict(self.headers)
        if cookie_hdr:
            dl_headers["Cookie"] = cookie_hdr

        session = requests.Session()
        adapter = HTTPAdapter(pool_connections=max_workers + 4, pool_maxsize=max_workers + 4)
        session.mount("https://", adapter)
        session.mount("http://", adapter)
        session.headers.update(dl_headers)

        def _download_one(args, max_retries=4):
            idx, item = args
            url = item["secureUrl"] if isinstance(item, dict) else item
            decrypt_key = item.get("decryptKey") if isinstance(item, dict) else None

            raw = None
            last_err = None
            for attempt in range(max_retries):
                try:
                    resp = session.get(url, timeout=30)
                    if resp.status_code in (404, 410):
                        last_err = RuntimeError(f"HTTP {resp.status_code}")
                        break
                    resp.raise_for_status()
                    chunk = resp.content
                    if decrypt_key and len(chunk) > 28:
                        key = _decode_kakao_key(decrypt_key)
                        plain = _aes_gcm_decrypt(key, chunk[:12], chunk[12:-16], chunk[-16:])
                    else:
                        plain = chunk

                    if self._is_valid_image_bytes(plain):
                        raw = plain
                        break
                    last_err = ValueError(f"Bytes inválidos após decodificação ({len(plain)} bytes)")
                except Exception as e:
                    last_err = e

                if attempt < max_retries - 1:
                    time.sleep(min(0.8 * (2 ** attempt), 5.0))

            if not raw:
                logger.error(f"[KakaoPage] Erro na página #{idx + 1}: {last_err}")
                return None

            ext = "jpg"
            if raw.startswith(b"\x89PNG\r\n\x1a\n"):
                ext = "png"
            elif raw.startswith(b"\xff\xd8\xff"):
                ext = "jpg"
            elif raw.startswith(b"RIFF") and raw[8:12] == b"WEBP":
                ext = "webp"
            elif raw[4:8] == b"ftyp" and b"avif" in raw[8:12]:
                ext = "avif"

            if ext in ("avif", "webp"):
                try:
                    from PIL import Image
                    img = Image.open(io.BytesIO(raw))
                    if img.mode not in ("RGB", "RGBA"):
                        img = img.convert("RGBA")
                    buf = io.BytesIO()
                    img.save(buf, format="PNG")
                    raw = buf.getvalue()
                    ext = "png"
                except Exception as e:
                    logger.error(f"[KakaoPage] Erro ao converter {ext} para PNG: {e}")

            filepath = os.path.join(target_dir, f"{idx + 1:03d}.{ext}")
            with open(filepath, "wb") as f:
                f.write(raw)
            return filepath

        try:
            with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
                results = list(executor.map(_download_one, enumerate(files)))

            failed = [(idx, files[idx]) for idx, r in enumerate(results) if r is None]
            if failed:
                logger.warning(
                    f"[KakaoPage][{chapter_name}] {len(failed)}/{len(files)} páginas falharam; retentando sequencialmente..."
                )
                for idx, item in failed:
                    time.sleep(0.3)
                    results[idx] = _download_one((idx, item), max_retries=3)
        finally:
            session.close()

        saved_count = sum(1 for r in results if r is not None)
        logger.info(f"[KakaoPage][{chapter_name}] {saved_count}/{len(files)} páginas salvas.")
        return saved_count
