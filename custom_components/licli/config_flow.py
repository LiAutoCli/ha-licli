"""Config flow for LiAuto CLI integration."""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import callback
from homeassistant.helpers.network import NoURLAvailableError, get_url
from homeassistant.helpers.selector import (
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)

from .const import (
    DOMAIN,
    CONF_MODE,
    CONF_HOST,
    CONF_TOKEN,
    CONF_ACTIVATION_CODE,
    CONF_SCAN_PROFILE,
    CONF_DRIVE_FREQUENT,
    DEFAULT_SCAN_PROFILE,
    DEFAULT_DRIVE_FREQUENT,
    SCAN_PROFILES,
    MODE_HTTP,
    MODE_LOCAL,
    DEFAULT_HTTP_PORT,
)
from .client import (
    LicliClient,
    LicliLoginSession,
    LicliSmsLoginSession,
    LicliError,
)
from .captcha import async_ensure_view, register_captcha

_LOGGER = logging.getLogger(__name__)

STEP_MODE = "mode"
STEP_HTTP = "http"
STEP_LOCAL = "local"
STEP_LOCAL_ACTION = "local_action"
STEP_LOCAL_REUSE = "local_reuse"
STEP_LOCAL_REAUTH = "local_reauth"
STEP_LOCAL_TOKEN = "local_token"
STEP_LOCAL_SMS = "local_sms"
STEP_SMS_PHONE = "sms_phone"
STEP_SMS_CAPTCHA = "sms_captcha"
STEP_SMS_CODE = "sms_code"
STEP_REAUTH_LOCAL = "reauth_local"
STEP_REAUTH_HTTP_ACTION = "reauth_http_action"
STEP_HTTP_SMS = "http_sms"
STEP_HTTP_SMS_CODE = "http_sms_code"
STEP_RECONFIGURE_LOCAL = "reconfigure_local"
STEP_RECONFIGURE_HTTP = "reconfigure_http"
STEP_REAUTH_HTTP = "reauth_http"
STEP_OPTIONS_INIT = "init"


def _reuse_error(err: Exception) -> str:
    """Map a licli failure during credential validation to an error key."""
    code = getattr(err, "code", None)
    text = str(err).lower()
    if code in ("cred_expired", "cred_not_found", "cred_refresh_failed", "config_corrupt"):
        return "credentials_expired"
    if "credential expired" in text:
        return "credentials_expired"
    if code in (
        "license_invalid",
        "license_missing",
        "license_expired",
        "license_vin_mismatch",
        "activation_144011",
        "activation_144014",
    ):
        return "invalid_code"
    if "licen" in text:
        return "invalid_code"
    return "cannot_reuse"


_UNUSABLE_CREDENTIAL_CODES = frozenset(
    {"cred_expired", "cred_not_found", "cred_refresh_failed", "config_corrupt"}
)


class LicliConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for LiAuto CLI."""

    VERSION = 1

    def __init__(self) -> None:
        """Initialize flow."""
        self._mode: str | None = None
        self._host: str = f"http://127.0.0.1:{DEFAULT_HTTP_PORT}"
        self._token: str = ""
        self._code: str = ""
        self._login_session: LicliLoginSession | None = None
        self._sms_session: LicliSmsLoginSession | None = None
        self._sms_url: str | None = None
        self._sms_path: str = ""
        self._http_sms_client: LicliClient | None = None
        self._http_sms_id: str | None = None
        self._auth_url: str | None = None
        self._form_error: str | None = None
        self._reconfigure_entry: ConfigEntry | None = None
        self._reauth_entry: ConfigEntry | None = None

    # ------------------------------------------------------------------
    # Initial setup
    # ------------------------------------------------------------------

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Entry point: redirect to mode selection."""
        return await self.async_step_mode()

    async def async_step_mode(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose connection mode (menu)."""
        if user_input is not None:
            self._mode = user_input[CONF_MODE]
            if self._mode == MODE_HTTP:
                return await self.async_step_http()
            return await self.async_step_local()

        return self.async_show_menu(
            step_id=STEP_MODE,
            menu_options=[MODE_HTTP, MODE_LOCAL],
        )

    async def async_step_http(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Configure HTTP mode."""
        errors: dict[str, str] = {}
        if user_input is not None:
            self._host = user_input.get(CONF_HOST, self._host)
            self._token = user_input.get(CONF_TOKEN, "")
            try:
                client = LicliClient(
                    self.hass,
                    {
                        CONF_MODE: MODE_HTTP,
                        CONF_HOST: self._host,
                        CONF_TOKEN: self._token,
                    },
                )
                vehicles = await client.vehicles()
                if not vehicles:
                    errors["base"] = "no_vehicles"
                else:
                    return self.async_create_entry(
                        title=f"LiAuto CLI ({self._host})",
                        data={
                            CONF_MODE: MODE_HTTP,
                            CONF_HOST: self._host,
                            CONF_TOKEN: self._token,
                        },
                    )
            except LicliError as err:
                _LOGGER.error("HTTP validation failed: %s", err)
                if getattr(err, "code", None) in _UNUSABLE_CREDENTIAL_CODES:
                    return await self.async_step_http_sms()
                errors["base"] = "cannot_connect"
            except Exception as err:  # noqa: BLE001
                _LOGGER.error("HTTP validation failed: %s", err)
                errors["base"] = "cannot_connect"

        return self.async_show_form(
            step_id=STEP_HTTP,
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_HOST, default=self._host): str,
                    vol.Optional(CONF_TOKEN, default=self._token): str,
                }
            ),
            errors=errors,
        )

    async def async_step_http_sms(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Log in on a licli serve instance with an SMS code."""
        errors: dict[str, str] = {}
        if user_input is not None:
            phone = (user_input.get("phone") or "").strip()
            if not phone:
                errors["base"] = "phone_required"
            else:
                try:
                    client = LicliClient(
                        self.hass,
                        {
                            CONF_MODE: MODE_HTTP,
                            CONF_HOST: self._host,
                            CONF_TOKEN: self._token,
                        },
                    )
                    state = await client.sms_start(phone)
                except Exception as err:  # noqa: BLE001
                    _LOGGER.error("HTTP SMS login failed: %s", err)
                    errors["base"] = "sms_failed"
                else:
                    self._http_sms_client = client
                    self._http_sms_id = state.get("session_id")
                    if state.get("status") == "completed":
                        return self._finish_sms_login()
                    self._sms_url = (
                        state.get("captcha_url")
                        or state.get("tunnel_url")
                        or state.get("local_url")
                        or ""
                    )
                    return await self.async_step_http_sms_code()

        return self.async_show_form(
            step_id=STEP_HTTP_SMS,
            data_schema=vol.Schema({vol.Required("phone"): str}),
            errors=errors,
        )

    async def async_step_http_sms_code(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Collect the SMS code for a licli serve login."""
        errors: dict[str, str] = {}
        if user_input is not None:
            result = await self._async_submit_sms_code(user_input, errors)
            if result is not None:
                return result

        return self.async_show_form(
            step_id=STEP_HTTP_SMS_CODE,
            data_schema=vol.Schema({vol.Required("code"): str}),
            errors=errors,
            description_placeholders={"captcha_url": self._sms_url or ""},
        )

    async def async_step_local(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Local mode, first step: collect the activation code.

        `licli status`/`control` require LICLI_CODE, so it is mandatory here.
        """
        errors: dict[str, str] = {}
        if user_input is not None:
            code = (user_input.get(CONF_ACTIVATION_CODE) or "").strip()
            if not code:
                errors["base"] = "code_required"
            else:
                self._code = code
                return await self.async_step_local_action()

        if self._form_error:
            errors["base"] = self._form_error
            self._form_error = None

        return self.async_show_form(
            step_id=STEP_LOCAL,
            data_schema=vol.Schema({vol.Required(CONF_ACTIVATION_CODE): str}),
            errors=errors,
        )

    async def async_step_local_action(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Local mode, second step: reuse existing config or re-authorize."""
        return self.async_show_menu(
            step_id=STEP_LOCAL_ACTION,
            menu_options=[STEP_LOCAL_REUSE, STEP_LOCAL_REAUTH, STEP_LOCAL_SMS],
        )

    async def async_step_local_reuse(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Reuse credentials already in .storage/licli, validating the code."""
        try:
            client = LicliClient(
                self.hass,
                {CONF_MODE: MODE_LOCAL, CONF_ACTIVATION_CODE: self._code},
            )
            vehicles = await client.vehicles()
            if not vehicles:
                self._form_error = "no_vehicles_reuse"
            else:
                # `status` requires a valid activation code -> validates it too.
                await client.status(vehicles[0]["vin"])
                return self.async_create_entry(
                    title="LiAuto CLI (local)",
                    data={CONF_MODE: MODE_LOCAL, CONF_ACTIVATION_CODE: self._code},
                )
        except LicliError as err:
            _LOGGER.error("Reuse validation failed: %s", err)
            self._form_error = _reuse_error(err)
        except Exception as err:  # noqa: BLE001
            _LOGGER.error("Reuse validation failed: %s", err)
            self._form_error = "cannot_reuse"

        return await self.async_step_local()

    async def async_step_local_reauth(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Re-authorize: start OAuth login and show the authorization URL."""
        if user_input is not None:
            return await self.async_step_local_token()

        if self._login_session is None:
            self._login_session = LicliLoginSession(self.hass, self._code or None)
            try:
                self._auth_url = await self._login_session.async_start()
            except Exception as err:  # noqa: BLE001
                _LOGGER.error("Login start failed: %s", err)
                self._login_session = None
                if self._reauth_entry is not None:
                    return self.async_abort(reason="login_start_failed")
                self._form_error = "login_start_failed"
                return await self.async_step_local()

        return self.async_show_form(
            step_id=STEP_LOCAL_REAUTH,
            data_schema=vol.Schema({vol.Optional("confirm", default=True): bool}),
            description_placeholders={"auth_url": self._auth_url or ""},
        )

    async def async_step_local_token(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Local mode: paste the token JSON returned after login."""
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                if self._login_session is None:
                    raise LicliError("session expired")
                await self._login_session.async_submit(user_input.get("token_json", ""))
                return self._finish_local_login()
            except Exception as err:  # noqa: BLE001
                _LOGGER.error("Token submit failed: %s", err)
                errors["base"] = "token_invalid"

        return self.async_show_form(
            step_id=STEP_LOCAL_TOKEN,
            data_schema=vol.Schema({vol.Required("token_json"): str}),
            errors=errors,
        )

    # ------------------------------------------------------------------
    # Local SMS login (also used for reauth)
    # ------------------------------------------------------------------

    async def async_step_sms_phone(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle submission of the local SMS phone form."""
        return await self.async_step_local_sms(user_input)

    async def async_step_local_sms(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Start SMS login; show the CAPTCHA tunnel URL when required."""
        errors: dict[str, str] = {}
        if user_input is not None:
            phone = (user_input.get("phone") or "").strip()
            if not phone:
                errors["base"] = "phone_required"
            else:
                try:
                    self._sms_session = LicliSmsLoginSession(
                        self.hass, self._code or None
                    )
                    state = await self._sms_session.async_start(phone)
                except Exception as err:  # noqa: BLE001
                    _LOGGER.error("SMS login failed: %s", err)
                    if self._sms_session is not None:
                        self._sms_session.close()
                    self._sms_session = None
                    errors["base"] = "sms_failed"
                else:
                    if state["status"] == "completed":
                        return self._finish_local_login()
                    if state["status"] == "captcha_required":
                        self._sms_url = self._captcha_proxy_url(
                            state.get("local_url") or ""
                        )
                        return await self.async_step_sms_captcha()
                    return await self.async_step_sms_code()

        return self.async_show_form(
            step_id=STEP_SMS_PHONE,
            data_schema=vol.Schema({vol.Required("phone"): str}),
            errors=errors,
        )

    async def async_step_sms_captcha(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show the CAPTCHA link and collect the SMS code."""
        errors: dict[str, str] = {}
        if user_input is not None:
            result = await self._async_submit_sms_code(user_input, errors)
            if result is not None:
                return result

        return self.async_show_form(
            step_id=STEP_SMS_CAPTCHA,
            data_schema=vol.Schema({vol.Required("code"): str}),
            errors=errors,
            description_placeholders={
                "captcha_url": self._sms_url or "",
                "captcha_path": self._sms_path,
            },
        )

    async def async_step_sms_code(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Collect the SMS code when no CAPTCHA was required."""
        errors: dict[str, str] = {}
        if user_input is not None:
            result = await self._async_submit_sms_code(user_input, errors)
            if result is not None:
                return result

        return self.async_show_form(
            step_id=STEP_SMS_CODE,
            data_schema=vol.Schema({vol.Required("code"): str}),
            errors=errors,
        )

    async def _async_submit_sms_code(
        self, user_input: dict[str, Any], errors: dict[str, str]
    ) -> ConfigFlowResult | None:
        """Forward the code to the running login process."""
        code = (user_input.get("code") or "").strip()
        if not code:
            errors["base"] = "code_required"
            return None

        if self._mode == MODE_HTTP:
            if self._http_sms_client is None or self._http_sms_id is None:
                errors["base"] = "sms_failed"
                return None
            try:
                await self._http_sms_client.sms_verify(self._http_sms_id, code)
            except LicliError as err:
                _LOGGER.error("HTTP SMS verification failed: %s", err)
                if err.code == "invalid_code":
                    errors["base"] = "invalid_sms_code"
                else:
                    self._http_sms_client = None
                    self._http_sms_id = None
                    errors["base"] = "sms_failed"
                return None
            return self._finish_sms_login()

        if self._sms_session is None:
            errors["base"] = "sms_failed"
            return None
        try:
            await self._sms_session.async_submit(code)
        except LicliError as err:
            _LOGGER.error("SMS verification failed: %s", err)
            if err.code == "invalid_code":
                errors["base"] = "invalid_sms_code"
            else:
                self._sms_session.close()
                self._sms_session = None
                errors["base"] = "sms_failed"
            return None
        return self._finish_local_login()

    def _finish_local_login(self) -> ConfigFlowResult:
        """Finish a local login: create the entry or update it on reauth."""
        if self._reauth_entry is not None:
            return self.async_update_reload_and_abort(
                self._reauth_entry, reason="reauth_successful"
            )
        return self.async_create_entry(
            title="LiAuto CLI (local)",
            data={CONF_MODE: MODE_LOCAL, CONF_ACTIVATION_CODE: self._code},
        )

    def _finish_sms_login(self) -> ConfigFlowResult:
        """Finish an SMS login for the active connection mode."""
        if self._mode != MODE_HTTP:
            return self._finish_local_login()
        if self._reauth_entry is not None:
            return self.async_update_reload_and_abort(
                self._reauth_entry, reason="reauth_successful"
            )
        return self.async_create_entry(
            title=f"LiAuto CLI ({self._host})",
            data={
                CONF_MODE: MODE_HTTP,
                CONF_HOST: self._host,
                CONF_TOKEN: self._token,
            },
        )

    def _captcha_proxy_url(self, local_url: str) -> str:
        """Expose the loopback CAPTCHA listener through Home Assistant."""
        async_ensure_view(self.hass)
        proxy_id = register_captcha(local_url)
        if proxy_id is None:
            self._sms_path = ""
            return local_url
        self._sms_path = f"/api/licli/captcha/{proxy_id}"
        return f"{self._base_url()}{self._sms_path}"

    def _base_url(self) -> str:
        """Return the URL the user is currently browsing Home Assistant on."""
        try:
            return get_url(self.hass, require_current_request=True).rstrip("/")
        except NoURLAvailableError:
            pass
        try:
            return get_url(self.hass, allow_internal=True).rstrip("/")
        except NoURLAvailableError:
            return ""

    # ------------------------------------------------------------------
    # Reconfigure (from the entry's gear menu) — no need to delete/re-add
    # ------------------------------------------------------------------

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Reconfigure an existing entry, mode-aware."""
        entry = self._get_reconfigure_entry()
        self._reconfigure_entry = entry
        self._mode = entry.data.get(CONF_MODE, MODE_LOCAL)
        self._host = entry.data.get(CONF_HOST, self._host)
        self._token = entry.data.get(CONF_TOKEN, "")
        self._code = entry.data.get(CONF_ACTIVATION_CODE, "")

        if self._mode == MODE_HTTP:
            return await self.async_step_reconfigure_http()
        return await self.async_step_reconfigure_local()

    async def async_step_reconfigure_local(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Reconfigure local mode: update the activation code."""
        errors: dict[str, str] = {}
        entry = self._reconfigure_entry
        assert entry is not None

        if user_input is not None:
            code = (user_input.get(CONF_ACTIVATION_CODE) or "").strip()
            if not code:
                errors["base"] = "code_required"
            else:
                try:
                    client = LicliClient(
                        self.hass,
                        {CONF_MODE: MODE_LOCAL, CONF_ACTIVATION_CODE: code},
                    )
                    vehicles = await client.vehicles()
                    if not vehicles:
                        errors["base"] = "no_vehicles"
                    else:
                        await client.status(vehicles[0]["vin"])
                        return self.async_update_reload_and_abort(
                            entry,
                            data_updates={CONF_ACTIVATION_CODE: code},
                        )
                except LicliError as err:
                    _LOGGER.error("Reconfigure validation failed: %s", err)
                    errors["base"] = _reuse_error(err)
                except Exception as err:  # noqa: BLE001
                    _LOGGER.error("Reconfigure validation failed: %s", err)
                    errors["base"] = "cannot_reuse"

        return self.async_show_form(
            step_id=STEP_RECONFIGURE_LOCAL,
            data_schema=vol.Schema(
                {vol.Required(CONF_ACTIVATION_CODE, default=self._code): str}
            ),
            errors=errors,
        )

    async def async_step_reconfigure_http(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Reconfigure HTTP mode: update host/token."""
        errors: dict[str, str] = {}
        entry = self._reconfigure_entry
        assert entry is not None

        if user_input is not None:
            host = user_input.get(CONF_HOST, self._host)
            token = user_input.get(CONF_TOKEN, "")
            try:
                client = LicliClient(
                    self.hass,
                    {CONF_MODE: MODE_HTTP, CONF_HOST: host, CONF_TOKEN: token},
                )
                vehicles = await client.vehicles()
                if not vehicles:
                    errors["base"] = "no_vehicles"
                else:
                    return self.async_update_reload_and_abort(
                        entry,
                        data_updates={CONF_HOST: host, CONF_TOKEN: token},
                    )
            except Exception as err:  # noqa: BLE001
                _LOGGER.error("Reconfigure validation failed: %s", err)
                errors["base"] = "cannot_connect"

        return self.async_show_form(
            step_id=STEP_RECONFIGURE_HTTP,
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_HOST, default=self._host): str,
                    vol.Optional(CONF_TOKEN, default=self._token): str,
                }
            ),
            errors=errors,
        )

    # ------------------------------------------------------------------
    # Reauth (triggered by ConfigEntryAuthFailed, e.g. expired credential)
    # ------------------------------------------------------------------

    async def async_step_reauth(
        self, entry_data: dict[str, Any]
    ) -> ConfigFlowResult:
        """Start re-authorization for an entry whose credential expired."""
        entry = self._get_reauth_entry()
        self._reauth_entry = entry
        self._mode = entry.data.get(CONF_MODE, MODE_LOCAL)
        self._code = entry.data.get(CONF_ACTIVATION_CODE, "")
        self._host = entry.data.get(CONF_HOST, self._host)
        self._token = entry.data.get(CONF_TOKEN, "")
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Route reauthorization by connection mode."""
        if self._mode == MODE_HTTP:
            return await self.async_step_reauth_http_action()
        return await self.async_step_reauth_local()

    async def async_step_reauth_http_action(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose between updating the server settings and SMS login."""
        return self.async_show_menu(
            step_id=STEP_REAUTH_HTTP_ACTION,
            menu_options=[STEP_REAUTH_HTTP, STEP_HTTP_SMS],
        )

    async def async_step_reauth_http(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Update the licli serve address and bearer token."""
        errors: dict[str, str] = {}
        entry = self._reauth_entry
        assert entry is not None

        if user_input is not None:
            host = user_input.get(CONF_HOST, self._host)
            token = user_input.get(CONF_TOKEN, "")
            self._host = host
            self._token = token
            try:
                client = LicliClient(
                    self.hass,
                    {CONF_MODE: MODE_HTTP, CONF_HOST: host, CONF_TOKEN: token},
                )
                vehicles = await client.vehicles()
                if not vehicles:
                    errors["base"] = "no_vehicles"
                else:
                    return self.async_update_reload_and_abort(
                        entry,
                        data_updates={CONF_HOST: host, CONF_TOKEN: token},
                        reason="reauth_successful",
                    )
            except LicliError as err:
                _LOGGER.error("HTTP reauth validation failed: %s", err)
                if getattr(err, "code", None) in _UNUSABLE_CREDENTIAL_CODES:
                    return await self.async_step_http_sms()
                errors["base"] = _reuse_error(err)
            except Exception as err:  # noqa: BLE001
                _LOGGER.error("HTTP reauth validation failed: %s", err)
                errors["base"] = "cannot_connect"

        return self.async_show_form(
            step_id=STEP_REAUTH_HTTP,
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_HOST, default=self._host): str,
                    vol.Optional(CONF_TOKEN, default=self._token): str,
                }
            ),
            errors=errors,
        )

    async def async_step_reauth_local(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose how to refresh the local credential."""
        return self.async_show_menu(
            step_id=STEP_REAUTH_LOCAL,
            menu_options=[STEP_LOCAL_SMS, STEP_LOCAL_REAUTH],
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> LicliOptionsFlow:
        """Return the options flow handler."""
        return LicliOptionsFlow()


class LicliOptionsFlow(OptionsFlow):
    """Options flow: tweak runtime settings without deleting the entry."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manage the integration options."""
        if user_input is not None:
            return self.async_create_entry(data=user_input)

        current = self.config_entry.options.get(
            CONF_SCAN_PROFILE, DEFAULT_SCAN_PROFILE
        )
        current_drive = self.config_entry.options.get(
            CONF_DRIVE_FREQUENT, DEFAULT_DRIVE_FREQUENT
        )
        return self.async_show_form(
            step_id=STEP_OPTIONS_INIT,
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_SCAN_PROFILE, default=current): SelectSelector(
                        SelectSelectorConfig(
                            options=list(SCAN_PROFILES),
                            translation_key=CONF_SCAN_PROFILE,
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                    vol.Required(
                        CONF_DRIVE_FREQUENT, default=current_drive
                    ): bool,
                }
            ),
        )
