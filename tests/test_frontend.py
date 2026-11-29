"""The child card is served and registered as Lovelace resource."""

from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component

from custom_components.schoolboost import frontend


def test_card_file_exists() -> None:
    assert frontend.CARD_PATH.is_file()
    text = frontend.CARD_PATH.read_text(encoding="utf-8")
    assert 'CARD_TYPE = "schoolboost-child-card"' in text
    # The card must only read: no service calls of its own.
    assert "callService" not in text


async def test_card_is_served(hass: HomeAssistant) -> None:
    hass.http = MagicMock(async_register_static_paths=AsyncMock())
    hass.config.components.add("frontend")
    with (
        patch.object(frontend, "add_extra_js_url") as add_url,
        patch.object(frontend, "_async_update_resource") as update_resource,
    ):
        await frontend.async_register_card(hass)
    configs = hass.http.async_register_static_paths.call_args.args[0]
    assert [c.url_path for c in configs] == [frontend.CARD_URL]
    url = add_url.call_args.args[1]
    assert url.startswith(f"{frontend.CARD_URL}?v=")
    assert update_resource.call_args.args[1] == url


async def test_not_served_without_frontend(hass: HomeAssistant) -> None:
    with patch.object(frontend, "add_extra_js_url") as add_url:
        await frontend.async_register_card(hass)
    add_url.assert_not_called()


async def test_resource_created_updated_removed(hass: HomeAssistant) -> None:
    assert await async_setup_component(hass, "lovelace", {})
    from homeassistant.components.lovelace.const import LOVELACE_DATA

    resources = hass.data[LOVELACE_DATA].resources

    def mine() -> list[str]:
        return [
            i["url"]
            for i in resources.async_items()
            if i["url"].startswith(frontend.CARD_URL)
        ]

    v1 = f"{frontend.CARD_URL}?v=1"
    await frontend._async_update_resource(hass, v1)
    await frontend._async_update_resource(hass, v1)
    assert mine() == [v1]
    v2 = f"{frontend.CARD_URL}?v=2"
    await frontend._async_update_resource(hass, v2)
    assert mine() == [v2]
    await frontend.async_remove_card_resource(hass)
    assert mine() == []


async def test_resource_without_lovelace(hass: HomeAssistant) -> None:
    await frontend._async_update_resource(hass, "/x")  # nothing raised
