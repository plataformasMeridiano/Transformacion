import asyncio
import json
import shutil
import logging
import re
from datetime import datetime
from pathlib import Path
from urllib.parse import quote
import base64

from playwright.async_api import async_playwright, TimeoutError as PlaywrightTimeout
from .base_scraper import BaseScraper

logger = logging.getLogger(__name__)

_TIMEOUT = 30_000
_GQL_URL       = "https://home.max.capital/backend/api/graphql"
_DOWNLOAD_BASE = "https://home.max.capital/backend/api/v1/files/receipts/pdf"
_HOME_URL      = "https://home.max.capital/"
_PROFILE_DIR   = Path(__file__).parent.parent / "browser_profiles" / "maxcapital"
_CHROME_PATH   = "/usr/bin/google-chrome-stable"
# Keycloak de Max renombró los campos del login: hasta el 20/11/2026 eran #usernameLoginWeb /
# #passwordLoginWeb; desde entonces son #username / #password. Se aceptan los dos formatos.
_SEL_USUARIO = "#usernameLoginWeb, #username"
_SEL_CLAVE   = "#passwordLoginWeb, #password"
_LOGIN_INTENTOS = 3

# Códigos de operación en el campo "detail"
# detail = "Boleto / 37087 / APTOMCONC / 0 / $"
_DEFAULT_CAUCION_CODES     = frozenset({"APTOMCONC", "APTOMFUTC"})  # tomadoras
_DEFAULT_COLOCADORAS_CODES = frozenset({"APCOLCON",  "APCOLFUT"})   # colocadoras


class MaxCapitalScraper(BaseScraper):
    """
    Scraper para Max Capital (Next.js + Keycloak SSO + GraphQL API).

    Flujo de login:
        1. Navegar a home.max.capital — redirige a sso.max.capital (Keycloak)
        2. Esperar #usernameLoginWeb y completar credenciales
        3. Submit → wait_for_url sin sso.max.capital
        4. Retornar True (la pantalla "Select account" queda pendiente)
        NOTA: la selección de cuenta se hace en download_tickets, una vez por cuenta.

    Flujo de descarga (download_tickets):
        Por cada cuenta configurada en opciones.cuentas:
        1. Navegar a home.max.capital para ver la pantalla "Select account"
        2. Esperar radio buttons (input[type='radio'])
        3. Seleccionar el radio que contenga cuenta.numero en su texto
        4. Click en "Continue"
        5. Navegar a /en/account/movements/monetary?from=FECHA&to=FECHA&select=OPERATION
        6. Capturar respuesta GQL getCurrencyTransactionsAccount
        7. Descargar PDFs via fetch() del browser (evita bloqueo Cloudflare)
        8. Guardar en dest_dir/{cuenta.nombre}/{tipo}/ si hay múltiples cuentas

    Configuración relevante en opciones:
        cuentas        (list[dict])  Lista de cuentas: {"nombre": str, "numero": int}
                                     numero debe matchear el número visible en el radio button.
                                     Si está vacío o ausente: selecciona el primer radio (compat).
        caucion_codes      (list[str])   Códigos en "detail" que identifican cauciones tomadoras.
                                         Default: ["APTOMCONC", "APTOMFUTC"].
        colocadoras_codes  (list[str])   Códigos en "detail" que identifican cauciones colocadoras.
                                         Default: ["APCOLCON", "APCOLFUT"].
        fce_codes          (list[str])   Códigos que identifican ventas FCE-eCheq (ej. VCHDIF).
        ignorar_codes      (list[str])   Códigos a descartar: operaciones que el portal
                                         lista entre los boletos pero no procesamos
                                         (licitaciones, compra/venta exterior).
        tipo_operacion     (list[str])   Subtipos a descargar: "Cauciones", "Cauciones Colocadoras", "Pases".
    """

    def __init__(self, alyc_config: dict, general_config: dict):
        super().__init__(alyc_config, general_config)
        codes = self.opciones.get("caucion_codes")
        self._caucion_codes = (
            frozenset(c.upper() for c in codes)
            if codes is not None
            else _DEFAULT_CAUCION_CODES
        )
        col_codes = self.opciones.get("colocadoras_codes")
        self._colocadoras_codes = (
            frozenset(c.upper() for c in col_codes)
            if col_codes is not None
            else _DEFAULT_COLOCADORAS_CODES
        )
        titulos_codes = self.opciones.get("titulos_codes", [])
        self._titulos_codes = frozenset(c.upper() for c in titulos_codes)
        fce_codes = self.opciones.get("fce_codes", [])
        self._fce_codes = frozenset(c.upper() for c in fce_codes)
        ignorar_codes = self.opciones.get("ignorar_codes", [])
        self._ignorar_codes = frozenset(c.upper() for c in ignorar_codes)
        self._auth_token: str | None = None
        self._gql_movements: dict | None = None
        self._context = None   # persistent context (no _browser)
        self._profile_dir = Path(self.opciones.get("profile_dir", str(_PROFILE_DIR)))

    async def __aenter__(self):
        # Perfil persistente: home.max.capital está detrás de Cloudflare y a un
        # contexto nuevo le planta un desafío Turnstile que nunca se resuelve
        # solo — el formulario de Keycloak no llega a renderizar y el login
        # expira. Con el perfil se conserva la cookie `cf_clearance` entre
        # corridas y el desafío no se vuelve a plantear.
        # `perfil_efimero`: arrancar siempre con un perfil vacío. Desde el 15/10/2026 el
        # perfil persistente quedaba marcado por Cloudflare después de la primera
        # corrida y el desafío no se resolvía ni con los reintentos (17 días sin bajar
        # nada); un perfil nuevo pasa el desafío en el primer reintento.
        if self.opciones.get("perfil_efimero"):
            shutil.rmtree(self._profile_dir, ignore_errors=True)
        self._profile_dir.mkdir(parents=True, exist_ok=True)
        self._playwright = await async_playwright().start()
        chrome = {"executable_path": _CHROME_PATH} if Path(_CHROME_PATH).exists() else {}
        self._context = await self._playwright.chromium.launch_persistent_context(
            str(self._profile_dir),
            headless=self.headless,
            accept_downloads=True,
            args=["--disable-blink-features=AutomationControlled"],
            **chrome,
        )
        self._page = (
            self._context.pages[0] if self._context.pages
            else await self._context.new_page()
        )
        return self

    def _classify_tipo(self, detail: str) -> str | None:
        """Clasifica un boleto como 'Cauciones', 'Cauciones Colocadoras', 'Títulos',
        'Venta FCE-eCheq' o 'Pases'. Devuelve None si el movimiento debe descartarse.

        detail format: "Boleto / 37087 / APTOMCONC / 0 / $"
                       "Boleto MAE #76022 / CPA / 0 / ... / $"

        El endpoint devuelve con `downloadId` muchos documentos que no son boletos
        de operación (Comprobante de Pago, Nota de Crédito, Renta, Amortización,
        Recibo de Cobro, Liquidación de Rescate/Suscripción, Interest payment).
        Todos los boletos reales empiezan con "Boleto"; el resto se descarta, si no
        cae en el default 'Pases'.
        """
        parts = [p.strip().upper() for p in detail.split("/")]
        if not parts or not parts[0].startswith("BOLETO"):
            return None
        for part in parts:
            if part in self._ignorar_codes:
                return None
            if part in self._fce_codes:
                return "Venta FCE-eCheq"
            if part in self._caucion_codes:
                return "Cauciones"
            if part in self._colocadoras_codes:
                return "Cauciones Colocadoras"
            if self._titulos_codes and part in self._titulos_codes:
                return "Títulos"
        return "Pases"

    def _setup_interceptors(self, page):
        """Registra los interceptores de requests/responses para capturar token y GQL."""

        async def on_request(req):
            hdrs = dict(req.headers)
            if "authorization" in hdrs and hdrs["authorization"].startswith("Bearer"):
                self._auth_token = hdrs["authorization"]

        async def on_response(resp):
            if "graphql" in resp.url:
                try:
                    req_body = resp.request.post_data or ""
                    parsed = json.loads(req_body) if req_body else {}
                    if parsed.get("operationName") == "getCurrencyTransactionsAccount":
                        self._gql_movements = await resp.json()
                except Exception:
                    pass

        page.on("request", on_request)
        page.on("response", on_response)

    async def login(self) -> bool:
        page = self._page
        timeout = self.opciones.get("timeout_ms", _TIMEOUT)

        # Registrar interceptores desde el inicio para capturar Bearer token
        self._setup_interceptors(page)

        logger.info("[%s] Navegando a %s", self.nombre, self.url_login)
        await page.goto(self.url_login, wait_until="domcontentloaded", timeout=timeout)

        # Esperar formulario Keycloak (el JS redirect puede tardar).
        # Con el perfil vacío la primera navegación se come el desafío de
        # Cloudflare y el formulario no renderiza; el desafío se resuelve unos
        # segundos después y deja `cf_clearance` en el perfil, así que el
        # reintento entra derecho. Sin esto se perdía la corrida entera.
        # Se espera el formulario O la pantalla de selección de cuenta: con el
        # perfil persistente la sesión puede seguir viva y el portal saltea
        # Keycloak por completo, así que esperar solo el formulario expiraba
        # estando ya autenticado.
        logger.info("[%s] Esperando formulario Keycloak", self.nombre)
        for intento in range(1, _LOGIN_INTENTOS + 1):
            try:
                await page.wait_for_selector(f"{_SEL_USUARIO}, input[type='radio']",
                                             timeout=timeout)
                break
            except PlaywrightTimeout:
                titulo = (await page.title()) or ""
                bloqueo = ("desafío Cloudflare" if "moment" in titulo.lower()
                           or "verif" in titulo.lower() else f"título {titulo!r}")
                if intento == _LOGIN_INTENTOS:
                    logger.error("[%s] Login bloqueado (%s) tras %d intentos",
                                 self.nombre, bloqueo, _LOGIN_INTENTOS)
                    raise
                logger.warning("[%s] Login bloqueado (%s) — reintento %d/%d",
                               self.nombre, bloqueo, intento, _LOGIN_INTENTOS)
                await page.goto(self.url_login, wait_until="domcontentloaded",
                                timeout=timeout)
        if not await page.query_selector(_SEL_USUARIO):
            logger.info("[%s] Sesión del perfil todavía válida — se omite Keycloak",
                        self.nombre)
            return True

        logger.info("[%s] Keycloak URL: %s", self.nombre, page.url)

        await page.fill(_SEL_USUARIO, self.usuario)
        await page.fill(_SEL_CLAVE, self.contrasena)
        await page.click("input[type='submit'], button[type='submit']")
        await page.wait_for_url(lambda u: "sso.max.capital" not in u, timeout=timeout)
        await page.wait_for_timeout(2000)

        # La pantalla "Select account" queda pendiente — la resuelve download_tickets.
        logger.info("[%s] SSO completado — URL: %s", self.nombre, page.url)
        return True

    async def _select_account(self, numero: int | None, timeout: int) -> bool:
        """
        Navega a home.max.capital, espera la pantalla de selección de cuenta,
        selecciona el radio que contiene `numero` en su texto (o el primero si
        `numero` es None), y hace click en Continue.

        Retorna True si la selección fue exitosa, False si no aparecen radios.
        """
        page = self._page
        await page.goto(_HOME_URL, wait_until="domcontentloaded", timeout=timeout)
        await page.wait_for_timeout(2000)

        # Esperar la pantalla de selección de cuenta
        try:
            await page.wait_for_selector("input[type='radio']", timeout=10_000)
        except Exception:
            logger.warning("[%s] Pantalla de selección de cuenta no apareció", self.nombre)
            return False

        if numero is not None:
            # Buscar el radio cuyo label contiene el número de cuenta
            radios = page.locator("input[type='radio']")
            count  = await radios.count()
            selected = False
            for idx in range(count):
                radio   = radios.nth(idx)
                # El label cambió de lugar en el portal (oct-2026): antes colgaba del
                # padre del radio, hoy el padre está vacío y el texto ("20759 -
                # Meridiano Norte Sa") está en el abuelo. Se mira ambos.
                txt = (await radio.locator("xpath=..").inner_text()
                       + " " + await radio.locator("xpath=../..").inner_text())
                if str(numero) in txt:
                    await radio.click(force=True)
                    selected = True
                    logger.info("[%s] Radio seleccionado: %s", self.nombre, txt.strip()[:60])
                    break
            if not selected:
                # NO se cae en "el primero": eso hacía que Pamat bajara los boletos
                # de Meridiano Norte (mismo comitente en el PDF) y que las tomas de
                # Pamat desde el 21/09/2026 nunca se descargaran, sin ningún error.
                logger.error("[%s] No se encontró radio para la cuenta %s", self.nombre, numero)
                return False
        else:
            await page.locator("input[type='radio']").first.click(force=True)

        await page.wait_for_timeout(500)
        await page.locator("button", has_text="Continue").click(force=True)
        await page.wait_for_timeout(3000)
        return True

    async def download_tickets(self, fecha: str, dest_dir: Path) -> list[Path]:
        """
        Descarga los boletos de la fecha indicada (YYYY-MM-DD).

        Con múltiples cuentas configuradas, la estructura de destino es:
            dest_dir/
            ├── MeridianoNorte/
            │   ├── Cauciones/
            │   └── Pases/
            └── Pamat/
                ├── Cauciones/
                └── Pases/

        Con una sola cuenta (o sin `cuentas` en opciones), estructura plana.
        """
        page         = self._page
        timeout      = self.opciones.get("timeout_ms", _TIMEOUT)
        tipos_config: list[str] = self.opciones.get("tipo_operacion", [])
        cuentas: list[dict]     = self.opciones.get("cuentas", [{}])
        fecha_dt  = datetime.strptime(fecha, "%Y-%m-%d")
        fecha_iso = fecha_dt.strftime("%Y-%m-%d")

        multi = len(cuentas) > 1 and any(c.get("nombre") for c in cuentas)

        downloaded: list[Path] = []

        for cuenta in cuentas:
            numero     = cuenta.get("numero")       # int o None
            cta_nombre = cuenta.get("nombre", "")

            # ── 1. Seleccionar cuenta ─────────────────────────────────────────
            logger.info("[%s] Seleccionando cuenta %s (%s)",
                        self.nombre, numero or "primera", cta_nombre or "default")
            ok = await self._select_account(numero, timeout)
            if not ok:
                logger.error("[%s] No se pudo seleccionar cuenta %s — omitiendo",
                             self.nombre, cta_nombre or "primera")
                continue

            dest_base = dest_dir / cta_nombre if (multi and cta_nombre) else dest_dir

            # ── 2. Navegar a movimientos monetarios ───────────────────────────
            self._gql_movements = None
            url = (
                f"https://home.max.capital/en/account/movements/monetary"
                f"?from={fecha_iso}&to={fecha_iso}&select=OPERATION"
            )
            logger.info("[%s] Navegando a movimientos %s [%s]",
                        self.nombre, fecha, cta_nombre or "default")
            await page.goto(url, wait_until="domcontentloaded", timeout=timeout)

            # Esperar a que el GQL call se dispare y se capture
            for _ in range(20):
                await page.wait_for_timeout(500)
                if self._gql_movements is not None:
                    break

            if self._gql_movements is None:
                logger.warning("[%s] GQL de movimientos no capturado para %s [%s]",
                               self.nombre, fecha, cta_nombre or "default")
                continue

            # ── 3. Filtrar boletos descargables ───────────────────────────────
            movs    = self._gql_movements.get("data", {}).get("currentAccountsMonetary", [])
            boletos = [m for m in movs if m.get("downloadId")]
            logger.info("[%s] Boletos descargables el %s [%s]: %d",
                        self.nombre, fecha, cta_nombre or "default", len(boletos))

            if not boletos:
                continue

            if not self._auth_token:
                logger.error("[%s] Bearer token no capturado", self.nombre)
                continue

            # ── 4. Descargar PDFs ─────────────────────────────────────────────
            for m in boletos:
                detail = m.get("detail", "")
                did    = m["downloadId"]
                tipo   = self._classify_tipo(detail)

                if tipo not in tipos_config:
                    logger.debug("[%s] Omitiendo %s (tipo '%s' no configurado)",
                                 self.nombre, detail, tipo)
                    continue

                dest_tipo_dir = dest_base / tipo
                dest_tipo_dir.mkdir(parents=True, exist_ok=True)

                # Extraer número de boleto del detail.
                # Formato caucion:  "Boleto / 37087 / APTOMCONC / ..."  → parts[1] = nro
                # Formato MAE:      "Boleto MAE #76022 / CPA / ..."     → nro en parts[0] tras "#"
                parts = [p.strip() for p in detail.split("/")]
                mae_match = re.search(r"#(\d+)", parts[0]) if parts else None
                if mae_match:
                    nro = mae_match.group(1)
                elif len(parts) > 1 and parts[1].isdigit():
                    nro = parts[1]
                else:
                    nro = str(m["id"])

                dl_url = f"{_DOWNLOAD_BASE}?downloadId={quote(did, safe='')}"
                logger.info("[%s] Descargando %s → tipo=%s [%s]",
                            self.nombre, detail, tipo, cta_nombre or "default")

                try:
                    # Descargar via fetch del browser (necesario para pasar Cloudflare)
                    result = await page.evaluate(
                        """async ([url, token]) => {
                            try {
                                const r = await fetch(url, {
                                    headers: { 'Authorization': token },
                                    credentials: 'include'
                                });
                                if (!r.ok) return { ok: false, status: r.status };
                                const buf = await r.arrayBuffer();
                                const bytes = new Uint8Array(buf);
                                let binary = '';
                                for (let i = 0; i < bytes.byteLength; i++)
                                    binary += String.fromCharCode(bytes[i]);
                                return { ok: true, status: r.status, b64: btoa(binary), len: buf.byteLength };
                            } catch(e) {
                                return { ok: false, error: e.toString() };
                            }
                        }""",
                        [dl_url, self._auth_token],
                    )

                    if not result.get("ok"):
                        logger.error("[%s] Descarga fallida — %s", self.nombre, result)
                        continue

                    body = base64.b64decode(result["b64"])
                    if body[:4] != b"%PDF":
                        logger.warning("[%s] Respuesta no es PDF para %s", self.nombre, detail)
                        continue

                    fname = dest_tipo_dir / f"BOLETO_{nro}.pdf"
                    fname.write_bytes(body)
                    logger.info("[%s] Guardado: %s (%d bytes)",
                                self.nombre, fname.name, len(body))
                    downloaded.append(fname)

                except Exception as exc:
                    logger.error("[%s] Error descargando %s — %s: %s",
                                 self.nombre, detail, type(exc).__name__, exc)

        logger.info("[%s] Total descargados: %d", self.nombre, len(downloaded))
        return downloaded
