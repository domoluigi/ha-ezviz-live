"""Setup and login against pyezvizapi 2: push needs a new kind of login.

The real client class builds the saved session; every cloud call is replaced.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

from pyezvizapi.client import PUSH_PROFILE as LIBRARY_PUSH_PROFILE, EzvizClient
from pyezvizapi.exceptions import EzvizAuthVerificationCode
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from homeassistant.config_entries import SOURCE_REAUTH, SOURCE_USER
from homeassistant.core import HomeAssistant

from custom_components.ezviz_live.const import (
    CONF_FEATURE_CODE,
    CONF_MAX_LIVE_SECONDS,
    CONF_TOKEN,
    DOMAIN,
    PUSH_PROFILE,
)

LEGACY_TOKEN = {
    "session_id": "s",
    "rf_session_id": "r",
    "username": "u",
    "api_url": "apiieu.ezvizlife.com",
}


@pytest.fixture(autouse=True)
def _enable(enable_custom_integrations):
    return


def test_push_profile_matches_library() -> None:
    assert PUSH_PROFILE == LIBRARY_PUSH_PROFILE


async def _setup(hass: HomeAssistant, token: dict, extra: dict):
    entry = MockConfigEntry(
        domain=DOMAIN, title="a@b.it", unique_id="a@b.it", data={CONF_TOKEN: token, **extra}
    )
    entry.add_to_hass(hass)
    hass.config.components.update({"ffmpeg", "http"})
    hass.http = MagicMock()
    mqtt = MagicMock()
    mqtt.get_push_diagnostics.return_value = {"worker_alive": True}
    forward = AsyncMock(return_value=True)
    with (
        patch.object(EzvizClient, "login", lambda self: self.export_token()),
        patch.object(EzvizClient, "get_device_infos", lambda self: {}),
        patch.object(EzvizClient, "get_device_messages_list", lambda self, **kw: {}),
        patch.object(EzvizClient, "get_mqtt_client", lambda self, **kw: mqtt),
        patch.object(hass.config_entries, "async_forward_entry_setups", forward),
        patch.object(hass.config_entries, "async_reload", AsyncMock()) as reload,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_TOKEN: {**token, "session_id": "new"}}
        )
        await hass.async_block_till_done()
        reloads_after_token = reload.await_count

        options = await hass.config_entries.options.async_init(entry.entry_id)
        await hass.config_entries.options.async_configure(
            options["flow_id"], {CONF_MAX_LIVE_SECONDS: 60}
        )
        await hass.async_block_till_done()
        reloads_after_options = reload.await_count

        flows = [
            f
            for f in hass.config_entries.flow.async_progress()
            if f["context"]["source"] == SOURCE_REAUTH
        ]
        if flows:
            # signing in again must reload exactly once
            with patch.object(EzvizClient, "enable_channel99", lambda self, code=None: {**token}):
                done = await hass.config_entries.flow.async_configure(
                    flows[0]["flow_id"], {"email": "a@b.it", "password": "not-a-real-one"}
                )
            await hass.async_block_till_done()
            assert done["reason"] == "reauth_successful"
            assert reload.await_count == reloads_after_options + 1
    return mqtt, flows, reloads_after_token, reloads_after_options


async def test_legacy_login_asks_reauth_and_polls(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    mqtt, flows, after_token, after_options = await _setup(hass, LEGACY_TOKEN, {})
    assert "update listener" not in caplog.text
    assert not mqtt.connect.called
    assert len(flows) == 1
    assert (after_token, after_options) == (0, 1)


async def test_push_login_connects(hass: HomeAssistant) -> None:
    code = "0" * 32
    token = {**LEGACY_TOKEN, "push_profile": PUSH_PROFILE, "feature_code": code}
    mqtt, flows, after_token, _ = await _setup(hass, token, {CONF_FEATURE_CODE: code})
    assert mqtt.connect.called
    assert not flows
    assert after_token == 0


async def test_flow_uses_push_login(hass: HomeAssistant) -> None:
    def _enrol(self, sms_code=None):
        self._token.update(
            {**LEGACY_TOKEN, "push_profile": PUSH_PROFILE, "feature_code": self.feature_code}
        )
        return self.export_token()

    hass.config.components.update({"ffmpeg", "http"})
    with (
        patch.object(EzvizClient, "enable_channel99", _enrol),
        patch("custom_components.ezviz_live.async_setup_entry", AsyncMock(return_value=True)),
    ):
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"email": "a@b.it", "password": "not-a-real-one"}
        )
    assert result["type"] == "create_entry"
    data = result["data"]
    assert len(data[CONF_FEATURE_CODE]) == 32
    assert data[CONF_TOKEN]["feature_code"] == data[CONF_FEATURE_CODE]


async def test_mfa_code_keeps_zeros_and_shows_rejection(hass: HomeAssistant) -> None:
    seen = []

    def _enrol(self, sms_code=None):
        seen.append(sms_code)
        if sms_code is None:
            raise EzvizAuthVerificationCode("x", code=6002, code_sent=True)
        if len(seen) == 2:
            raise EzvizAuthVerificationCode("x", reason="verification_incorrect", code=1011)
        self._token.update({**LEGACY_TOKEN, "push_profile": PUSH_PROFILE})
        return self.export_token()

    hass.config.components.update({"ffmpeg", "http"})
    with (
        patch.object(EzvizClient, "enable_channel99", _enrol),
        patch("custom_components.ezviz_live.async_setup_entry", AsyncMock(return_value=True)),
    ):
        flow = hass.config_entries.flow
        result = await flow.async_init(DOMAIN, context={"source": SOURCE_USER})
        result = await flow.async_configure(
            result["flow_id"], {"email": "a@b.it", "password": "not-a-real-one"}
        )
        assert result["step_id"] == "mfa" and not result["errors"]
        result = await flow.async_configure(result["flow_id"], {"mfa_code": "012345"})
        assert result["errors"] == {"base": "mfa_rejected"}
        result = await flow.async_configure(result["flow_id"], {"mfa_code": " 000042 "})
    assert result["type"] == "create_entry"
    assert seen == [None, "012345", "000042"]
