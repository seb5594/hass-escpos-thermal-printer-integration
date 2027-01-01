"""Config flow and print-job regressions for Bluetooth LE."""

from contextlib import asynccontextmanager
from hashlib import shake_256
from struct import pack, unpack
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from zlib import decompress

from bleak.exc import BleakError
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from PIL import Image
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.escpos_printer import _bluetooth_config
from custom_components.escpos_printer._config_flow import ble_steps
from custom_components.escpos_printer.capabilities.ble_profiles import (
    BlePrinterProfile,
    get_ble_profiles,
)
from custom_components.escpos_printer.const import CONF_CONNECTION_TYPE, DOMAIN
from custom_components.escpos_printer.device_action.capabilities import (
    async_get_action_capabilities,
    async_get_actions,
)
from custom_components.escpos_printer.diagnostics import async_get_config_entry_diagnostics
from custom_components.escpos_printer.printer import (
    ble_adapter,
    ble_transport,
    create_printer_adapter,
)
from custom_components.escpos_printer.printer.ble_adapter import BleRasterJob
from custom_components.escpos_printer.printer.ble_transport import BlePrinterLink
from custom_components.escpos_printer.sample_print import async_print_sample

_MAC = "AA:BB:CC:DD:EE:FF"
_A4_STOP = b"\x10\xff\xfe\x45"
_MODEL = BlePrinterProfile(
    name="Pocket printer", width=384, dialect="lujiang", model_names=("DP_D1",)
)


async def test_ble_config_flow_and_print_service(hass):  # type: ignore[no-untyped-def]
    """Discover an unnamed BLE device, reject the wrong firmware, then print a job."""
    api = Mock()
    api.async_last_service_info.return_value = None
    api.async_discovered_service_info.return_value = [
        SimpleNamespace(address=_MAC, name="Unknown", service_uuids=[])
    ]
    link = AsyncMock()
    link.advertised_name = "Unknown"
    link.read_model.side_effect = ["D11s", "DP-D1"]

    @asynccontextmanager
    async def open_link(*args):
        yield link

    with (
        patch.object(ble_steps, "bluetooth_api", return_value=api),
        patch.object(ble_steps, "get_ble_profiles", return_value={"pocket": _MODEL}),
        patch.object(ble_steps, "open_ble_printer", open_link),
        patch.object(ble_adapter, "open_ble_printer", open_link),
        patch("custom_components.escpos_printer.get_ble_profiles", return_value={"pocket": _MODEL}),
    ):
        flow = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
        flow_id = flow["flow_id"]
        flow = await hass.config_entries.flow.async_configure(
            flow_id, {CONF_CONNECTION_TYPE: "bluetooth_le"}
        )
        assert flow["step_id"] == "bluetooth_le"
        data = {"ble_profile": "pocket", "bt_mac": "__refresh__"}
        refreshed = await hass.config_entries.flow.async_configure(flow_id, data)
        assert refreshed["step_id"] == "bluetooth_le"
        selector = refreshed["data_schema"].schema["bt_mac"]
        assert selector.config["options"][0]["value"] == _MAC
        data["bt_mac"] = _MAC.lower()
        mismatch = await hass.config_entries.flow.async_configure(flow_id, data)
        assert mismatch["errors"] == {"base": "ble_model_mismatch"}
        result = await hass.config_entries.flow.async_configure(flow_id, data)
        assert result["type"] == "create_entry"
        assert result["data"]["bt_mac"] == _MAC
        assert result["data"]["line_width"] == 32
        entry = result["result"]
        assert entry.unique_id == f"bt:{_MAC.lower()}"
        await hass.async_block_till_done()
        assert isinstance(entry.runtime_data.adapter, ble_adapter.BlePrinterAdapter)

        sensor_id = er.async_get(hass).async_get_entity_id(
            "sensor", DOMAIN, f"{entry.entry_id}_last_print"
        )
        assert hass.states.get(sensor_id).state == "unknown"
        await hass.services.async_call(DOMAIN, "print_text", {"text": "Grüße"}, blocking=True)
        assert hass.states.get(sensor_id).state != "unknown"
        profile, raster, feed, density = link.print_job.await_args.args
        assert profile is _MODEL
        assert raster.startswith(b"\x1dv0\x00\x30\x00")
        assert any(raster[8:])
        assert feed == 80
        assert density is None
        assert entry.runtime_data.adapter.get_diagnostics()["last_print"] is not None

        await async_print_sample(hass, entry)
        diag = await async_get_config_entry_diagnostics(hass, entry)
        assert diag["entry"]["data"]["ble_profile"] == "pocket"
        assert _MAC not in str(diag)
        (device,) = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
        actions = await async_get_actions(hass, device.id)
        assert {"beep", "cut"}.isdisjoint(action["type"] for action in actions)
        caps = await async_get_action_capabilities(
            hass, next(action for action in actions if action["type"] == "print_text")
        )
        assert caps["extra_fields"]({"text": "Test", "cut": "none"})["cut"] == "none"

        reconfigure = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "reconfigure", "entry_id": entry.entry_id}
        )
        assert reconfigure["step_id"] == "reconfigure_bluetooth_le"
        link.read_model.side_effect = None
        link.read_model.return_value = "DP-D1"
        result = await hass.config_entries.flow.async_configure(reconfigure["flow_id"], data)
        assert result["reason"] == "reconfigure_successful"
        await hass.async_block_till_done()

        options = await hass.config_entries.options.async_init(entry.entry_id)
        assert options["step_id"] == "ble_settings"
        result = await hass.config_entries.options.async_configure(
            options["flow_id"], {"status_interval": 30}
        )
        assert result["errors"] == {"base": "bt_status_interval_too_low"}
        result = await hass.config_entries.options.async_configure(
            options["flow_id"], {"status_interval": 0}
        )
        assert result["type"] == "create_entry"
        await hass.async_block_till_done()


async def test_ble_job_failure_does_not_mark_success(hass):  # type: ignore[no-untyped-def]
    """A lost BLE connection cannot record a successful print."""
    config = await _bluetooth_config(
        hass,
        SimpleNamespace(data={"bt_mac": _MAC, "ble_profile": "luckprinter_384"}),
        {},
    )
    adapter = create_printer_adapter(config)
    link = AsyncMock()
    link.print_job.side_effect = BleakError("connection lost")

    @asynccontextmanager
    async def open_link(*args):
        yield link

    with (
        patch.object(ble_adapter, "open_ble_printer", open_link),
        pytest.raises(HomeAssistantError, match="ble_print_failed"),
    ):
        await adapter.print_text(hass, text="Test print")
    assert adapter.get_diagnostics()["last_print"] is None


@pytest.mark.parametrize(("dialect", "width", "rows"), [("lujiang", 384, 0), ("aiyin", 96, 240)])
async def test_ble_wire_protocol(dialect, width, rows):  # type: ignore[no-untyped-def]
    """Chunk writes to the advertised limit and use the matching job commands."""
    profile = BlePrinterProfile(name=dialect, width=width, dialect=dialect, label_rows=rows)
    writes = []
    char = SimpleNamespace(
        properties=["write-without-response"], max_write_without_response_size=20
    )
    client = AsyncMock()
    link = BlePrinterLink(client, char)

    async def write_reply(characteristic, payload, *, response):
        assert characteristic is char
        assert len(payload) <= 20
        assert response is False
        writes.append(payload)
        replies = {
            b"\x10\xff\x20\xf0": [b"DP_D1\x00"],
            b"\x10\xff\x40": [b"\x00"],
            b"\x10\xff\x84\x00": [b"OK"],
            b"\x10\xff\x10\x00\x01": [b"OK"],
            b"\x10\xff\xf1\x45": [b"O", b"K"],
            b"\x10\xff\xfe\x45": [b"\xaa"],
        }
        for reply in replies.get(payload, []):
            link.received(characteristic, bytearray(reply))

    client.write_gatt_char.side_effect = write_reply
    assert await link.read_model() == "DP_D1"

    job = BleRasterJob(profile)
    with Image.new("L", (width, 1), 255) as image:
        image.putpixel((0, 0), 0)
        job.image(image)
    raster = job.raster()
    assert unpack("<HH", raster[4:8]) == (width // 8, 1)
    assert raster[8:] == bytes([0x80]) + bytes(width // 8 - 1)

    await link.print_job(profile, raster, job.paper_feed(), 1)
    assert writes[:3] == [b"\x10\xff\x20\xf0", b"\x10\xff\x40", b"\x10\xff\x10\x00\x01"]
    if dialect == "aiyin":
        assert writes[3:] == [
            b"\x10\xff\x84\x00",
            bytes(12),
            b"\x10\xff\xfe\x01",
            raster,
            b"\x1d\x0c",
            b"\x10\xff\xfe\x45",
        ]
    else:
        assert writes[3:5] == [b"\x10\xff\xf1\x03", bytes(12)]
        assert b"".join(writes[5:-2]) == raster
        assert writes[-2:] == [b"\x1bJP", b"\x10\xff\xf1\x45"]


async def test_gatt_connection_uses_matching_characteristics_and_disconnects(hass):  # type: ignore[no-untyped-def]
    """Home Assistant may route a print through a proxy with several other GATT services."""
    api = Mock()
    api.async_last_service_info.return_value = None
    api.async_ble_device_from_address.return_value = device = SimpleNamespace(name="BLE printer")
    writer = SimpleNamespace(properties=["write"])
    notifier = SimpleNamespace(properties=["notify"])
    service = Mock()
    service.get_characteristic.side_effect = {
        "0000ff02-0000-1000-8000-00805f9b34fb": writer,
        "0000ff01-0000-1000-8000-00805f9b34fb": notifier,
    }.get
    client = AsyncMock()
    client.services = [service]

    with (
        patch.object(ble_transport, "bluetooth_api", return_value=api),
        patch.object(ble_transport, "establish_connection", return_value=client) as connect,
    ):
        async with ble_transport.open_ble_printer(hass, _MAC, 1) as link:
            client.start_notify.assert_awaited_once_with(notifier, link.received)
            await link.write(bytes(30))
    api.async_ble_device_from_address.assert_called_once_with(hass, _MAC, connectable=True)
    assert connect.await_args.args[1] is device
    assert [call.args[1] for call in client.write_gatt_char.await_args_list] == [
        bytes(20),
        bytes(10),
    ]
    assert all(call.kwargs["response"] for call in client.write_gatt_char.await_args_list)
    client.disconnect.assert_awaited_once()


def test_ble_label_bounds_and_body_spacing():
    """Oversized content fails before transmission and batch feeds stay ordered."""
    job = BleRasterJob(BlePrinterProfile(name="Label", width=96, dialect="aiyin", label_rows=240))
    job.ln(1)
    with Image.new("L", (96, 1), 0) as image:
        job.image(image)
    raster = job.raster()
    assert unpack("<HH", raster[4:8]) == (12, 25)
    assert raster[8:296] == bytes(288)
    assert raster[296:] == b"\xff" * 12

    with (
        Image.new("L", (96, 216), 0) as image,
        pytest.raises(HomeAssistantError, match="ble_job_too_long"),
    ):
        job.image(image)
    with (
        Image.new("L", (97, 1), 0) as image,
        pytest.raises(HomeAssistantError, match="ble_image_too_wide"),
    ):
        job.image(image)


async def test_ble_batch_rasterizes_qr_barcode_and_styled_text(hass):  # type: ignore[no-untyped-def]
    """Each service uses the same raster path, with alignment and software barcode output."""
    config = await _bluetooth_config(
        hass,
        SimpleNamespace(data={"bt_mac": _MAC, "ble_profile": "luckprinter_384"}),
        {},
    )
    adapter = create_printer_adapter(config)
    link = AsyncMock()

    @asynccontextmanager
    async def open_link(*args):
        yield link

    with patch.object(ble_adapter, "open_ble_printer", open_link):
        await adapter.print_text(
            hass,
            text="Ä",
            align="right",
            bold=True,
            underline="double",
            width=2,
            height=3,
            invert=True,
            density=6,
            font="b",
        )
        assert link.print_job.await_args.args[3] == 2
        await adapter.print_qr(hass, data="https://example.com", align="center")
        assert any(link.print_job.await_args.args[1][8:])
        await adapter.print_barcode(hass, code="123456", bc="CODE128", width=2)
        assert any(link.print_job.await_args.args[1][8:])
        await adapter.feed(hass, lines=2)
        assert link.print_job.await_args.args[1:3] == (b"", 48)

    with pytest.raises(HomeAssistantError, match="ble_unsupported"):
        await adapter.beep(hass)
    with pytest.raises(HomeAssistantError, match="ble_unsupported"):
        await adapter.cut(hass, mode="full")


async def test_ble_gatt_rejects_wrong_service_and_bad_status(hass):  # type: ignore[no-untyped-def]
    """Skip mock GATT services with no UART and reject open-cover status before printing."""
    assert ble_transport.bluetooth_api(hass) is None
    with pytest.raises(BleakError, match="not visible"):
        await ble_transport.open_ble_printer(hass, _MAC, 1).__aenter__()

    api = Mock()
    api.async_last_service_info.return_value = None
    client = AsyncMock()
    client.services = []
    api.async_ble_device_from_address.return_value = SimpleNamespace(name="BLE printer")
    with (
        patch.object(ble_transport, "bluetooth_api", return_value=api),
        patch.object(ble_transport, "establish_connection", return_value=client),
    ):
        with pytest.raises(ble_transport.BlePrinterMismatchError):
            await ble_transport.open_ble_printer(hass, _MAC, 1).__aenter__()
        client.disconnect.assert_awaited_once()

    char = SimpleNamespace(properties=["write"])
    link = BlePrinterLink(client, char)

    async def open_cover(*args, **kwargs):
        link.received(char, bytearray(b"\x02"))

    client.write_gatt_char.side_effect = open_cover
    with pytest.raises(HomeAssistantError, match="ble_printer_error"):
        await link.print_job(_MODEL, b"image", 80, None)
    assert client.write_gatt_char.await_count == 1


@pytest.mark.parametrize(
    ("name", "model", "preamble", "terminator"),
    [
        ("CRAFTS&CO|4777_BLEh\ufffd", "D1N-4777", "lujiang", b"\x10\xff\xf1\x45"),
        ("CRAFTS&CO|4777_BLE", "D1_LJ20C_KS_GY", "lujiang", b"\x10\xff\xf1\x45"),
        ("CRAFTS&CO_4777_BLE", "D1-4777", "aiyin", b"\x10\xff\xfe\x45"),
    ],
)
async def test_craftsco_4777_wire_variant(name, model, preamble, terminator):  # type: ignore[no-untyped-def]
    """Use the advertised name and firmware to choose the vendor's wire sequence."""
    profile = get_ble_profiles()["craftsco_4777"]
    assert profile.matches_advertisement(name)
    assert profile.width == 384
    char = Mock(properties=["write"])
    writes = []
    link = BlePrinterLink(AsyncMock(), char, name)

    async def reply(payload, **kwargs):
        writes.append(payload)
        if response := {
            b"\x10\xff\x40": b"\x00",
            b"\x10\xff\x20\xf0": model.encode("ascii"),
            terminator: b"\xaa",
        }.get(payload):
            link.received(char, bytearray(response))

    raster = b"\x1dv0\x00" + pack("<HH", 48, 2) + bytes(range(96))
    with patch.object(link, "write", side_effect=reply):
        await link.print_job(profile, raster, 80, None)
        assert writes[:2] == [b"\x10\xff\x40", b"\x10\xff\x20\xf0"]
        if preamble == "aiyin":
            expected_start = [b"\x10\xff\x84\x02", bytes(12), b"\x10\xff\xfe\x01"]
            assert writes[2:5] == expected_start
            assert writes[5:] == [raster, b"\x1bJP", terminator]
        else:
            expected_start = [b"\x10\xff\xf1\x03", bytes(12)]
            assert writes[2:4] == expected_start
            if model.startswith("D1_LJ20C_"):
                assert writes[4:] == [raster, b"\x1bJP", b"\x1b\xbb\xbb", terminator]
            else:
                compressed = writes[4]
                assert compressed[:2] == b"\x1f\x10"
                assert unpack(">HHI", compressed[2:10]) == (48, 2, len(compressed[10:]))
                assert compressed[10] == 0x28  # DEFLATE with the firmware's 1 KiB window
                assert decompress(compressed[10:]) == raster[8:]
                assert writes[5:] == [b"\x1bJP", terminator]

        writes.clear()
        with pytest.raises(HomeAssistantError) as exc_info:
            await link.print_job(get_ble_profiles()["luckprinter_384"], raster, 80, None)
        assert exc_info.value.translation_key == "ble_use_4777_profile"
        assert not writes
        await link.print_job(profile, b"", 48, None)
        mark = [b"\x1b\xbb\xbb"] if model.startswith("D1_LJ20C_") else []
        assert writes == [
            b"\x10\xff\x40",
            b"\x10\xff\x20\xf0",
            *expected_start,
            b"\x1bJ0",
            *mark,
            terminator,
        ]


async def test_reconfigure_generic_entry_as_craftsco_4777(hass):  # type: ignore[no-untyped-def]
    """Reconfigure the existing device without changing its entry identity."""
    profile = get_ble_profiles()["luckprinter_384"]
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=profile.name,
        unique_id=f"bt:{_MAC.lower()}",
        version=3,
        minor_version=1,
        data={
            "connection_type": "bluetooth",
            "bt_mac": _MAC,
            "ble_profile": "luckprinter_384",
            "timeout": 12.0,
        },
    )
    entry.add_to_hass(hass)
    name = "CRAFTS&CO|4777_BLEh\ufffd"
    device = SimpleNamespace(address=_MAC, name=name, service_uuids=[])
    api = Mock()
    api.async_discovered_service_info.return_value = [device]
    api.async_last_service_info.return_value = device
    api.async_ble_device_from_address.return_value = device
    link = AsyncMock(advertised_name=name)
    link.read_model.return_value = "D1-4777"

    @asynccontextmanager
    async def open_link(*args):
        yield link

    with (
        patch.object(ble_steps, "bluetooth_api", return_value=api),
        patch.object(ble_steps, "open_ble_printer", open_link),
        patch.object(ble_adapter, "open_ble_printer", open_link),
    ):
        flow = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "reconfigure", "entry_id": entry.entry_id}
        )
        assert flow["step_id"] == "reconfigure_bluetooth_le"
        field = next(key for key in flow["data_schema"].schema if key == "ble_profile")
        assert field.description["suggested_value"] == "craftsco_4777"
        rejected = await hass.config_entries.flow.async_configure(
            flow["flow_id"], {"ble_profile": "luckprinter_384", "bt_mac": _MAC}
        )
        assert rejected["errors"] == {"base": "ble_use_4777_profile"}
        result = await hass.config_entries.flow.async_configure(
            flow["flow_id"], {"ble_profile": "craftsco_4777", "bt_mac": _MAC}
        )
        assert result["reason"] == "reconfigure_successful"
        await hass.async_block_till_done()
        assert entry.data["ble_profile"] == "craftsco_4777"
        assert entry.unique_id == f"bt:{_MAC.lower()}"
        assert entry.title == get_ble_profiles()["craftsco_4777"].name


@pytest.mark.parametrize("overrun", [False, True])
async def test_craftsco_4777_large_compressed_raster(overrun):  # type: ignore[no-untyped-def]
    """Send a 384 x 319 image in paced chunks and report discarded data."""
    char = Mock(properties=["write-without-response"], max_write_without_response_size=244)
    client = AsyncMock()
    link = BlePrinterLink(client, char, "CRAFTS&CO|4777_BLE")
    chunks = []
    stop = b"\x10\xff\xf1\x45"

    async def send(_, data, *, response):
        if reply := {
            b"\x10\xff\x40": b"\x00",
            b"\x10\xff\x20\xf0": b"D1N-4777",
            stop: b"\xaa",
        }.get(data):
            link.received(char, bytearray(reply))
        if data.startswith(b"\x1f\x10") or (chunks and len(data) > 4):
            chunks.append(data)
            if overrun:
                link.received(char, bytearray(b"\xff\x10\x00\x00\x00\x00"))

    client.write_gatt_char.side_effect = send
    pixels = shake_256(b"designer raster").digest(48 * 319)
    raster = b"\x1dv0\x00" + pack("<HH", 48, 319) + pixels
    profile = get_ble_profiles()["craftsco_4777"]
    with patch.object(ble_transport.asyncio, "sleep", new=AsyncMock()) as sleep:
        if overrun:
            with pytest.raises(HomeAssistantError) as exc_info:
                await link.print_job(profile, raster, 80, None)
            assert exc_info.value.translation_key == "ble_buffer_overrun"
            assert len(chunks) == 1
            assert all(call.args[1] != stop for call in client.write_gatt_char.await_args_list)
        else:
            await link.print_job(profile, raster, 80, None)
            assert max(map(len, chunks)) == 100
            assert decompress(b"".join(chunks)[10:]) == pixels
            assert sleep.await_args_list.count(((0.04,), {})) == len(chunks)


def _raw_advertisement(name: bytes) -> bytes:
    flags = b"\x02\x01\x06"
    return flags + bytes([len(name) + 1, 0x09]) + name


def test_a_name_with_invalid_bytes_is_recovered_from_the_raw_advertisement():
    """The 4777 appends bytes that are not text; the stack then reports the address."""
    from custom_components.escpos_printer.capabilities.ble_profiles import craftsco_4777_variant
    from custom_components.escpos_printer.printer.ble_transport import advertised_name

    address = "5E:55:09:00:22:A0"
    info = SimpleNamespace(
        name=address,
        address=address,
        raw=_raw_advertisement(b"CRAFTS&CO|4777_BLE\xff\xfe\x80\x81"),
    )
    name = advertised_name(info)
    assert name == "CRAFTS&CO|4777_BLE"
    assert craftsco_4777_variant(name, "") == "compressed"


def test_a_readable_name_is_left_alone():
    from custom_components.escpos_printer.printer.ble_transport import advertised_name

    info = SimpleNamespace(name="Printer", address="AA:BB:CC:DD:EE:FF", raw=b"")
    assert advertised_name(info) == "Printer"
    assert advertised_name(SimpleNamespace(name="", address="AA"), "Fallback") == "Fallback"


def test_an_address_stays_when_no_raw_data_exists():
    from custom_components.escpos_printer.printer.ble_transport import advertised_name

    info = SimpleNamespace(name="AA:BB:CC:DD:EE:FF", address="AA:BB:CC:DD:EE:FF", raw=None)
    assert advertised_name(info) == "AA:BB:CC:DD:EE:FF"


def test_junk_after_the_name_is_cut_off():
    from custom_components.escpos_printer.printer.ble_transport import advertised_name

    address = "5E:55:09:00:22:A0"
    decoded = SimpleNamespace(name="CRAFTS&CO|4777_BLE���\x81", address=address)
    assert advertised_name(decoded) == "CRAFTS&CO|4777_BLE"
    raw = SimpleNamespace(
        name=address, address=address, raw=_raw_advertisement(b"CRAFTS&CO|4777_BLE\xef\xbf\xbd\xff")
    )
    assert advertised_name(raw) == "CRAFTS&CO|4777_BLE"


@pytest.mark.parametrize("name", ["", " ", "5E:55:09:00:CF:8E", "5e:55:09:00:cf:8e"])
def test_a_4777_without_a_usable_name_gets_the_common_firmware_variant(name):
    from custom_components.escpos_printer.capabilities.ble_profiles import craftsco_4777_variant

    assert craftsco_4777_variant(name, "") == "compressed"


def test_other_names_are_not_taken_for_a_4777():
    from custom_components.escpos_printer.capabilities.ble_profiles import craftsco_4777_variant

    assert craftsco_4777_variant("Some Other Printer", "") is None
    assert craftsco_4777_variant("CRAFTS&CO_4777", "") == "aiyin"


def _info(name, address, services=()):
    return SimpleNamespace(name=name, address=address, service_uuids=list(services), raw=None)


def _choices(infos, show_all=False):
    from custom_components.escpos_printer._config_flow.ble_steps import BleFlowMixin
    from custom_components.escpos_printer.capabilities.ble_profiles import get_ble_profiles

    api = SimpleNamespace(async_discovered_service_info=lambda hass, connectable: infos)
    flow = SimpleNamespace(hass=None, _ble_show_all=show_all)
    with patch.object(ble_steps, "bluetooth_api", return_value=api):
        return [
            (choice["value"], choice["label"])
            for choice in BleFlowMixin._ble_choices(flow, get_ble_profiles())
        ]


def test_the_nameless_sighting_of_a_printer_takes_over_its_name():
    """5E:... connects over BLE but has no name; 55:... carries it. Show one entry."""
    infos = [
        _info("CRAFTS&CO|4777", "55:55:09:00:CF:8E"),
        _info("5E:55:09:00:CF:8E", "5E:55:09:00:CF:8E"),
    ]
    values = dict(_choices(infos))
    assert values["5E:55:09:00:CF:8E"] == "CRAFTS&CO|4777 (5E:55:09:00:CF:8E)"
    assert "55:55:09:00:CF:8E" not in values


def test_unrelated_devices_are_hidden_until_requested():
    printer = _info("FICHERO_5836_BLE", "C9:48:8A:61:41:B3")
    other = _info("Soundbar", "00:21:7E:57:A7:77")
    by_service = _info("Mystery", "AA:AA:AA:AA:AA:01", ["0000ff00-0000-1000-8000-00805f9b34fb"])
    shown = _choices([printer, other, by_service])
    assert [value for value, _ in shown] == [
        "C9:48:8A:61:41:B3",
        "AA:AA:AA:AA:AA:01",
        "__show_all__",
        "__refresh__",
    ]
    everything = [value for value, _ in _choices([printer, other, by_service], show_all=True)]
    assert "00:21:7E:57:A7:77" in everything
    assert "__show_all__" not in everything


def test_all_devices_show_when_none_looks_like_a_printer():
    values = [value for value, _ in _choices([_info("Soundbar", "00:21:7E:57:A7:77")])]
    assert values == ["00:21:7E:57:A7:77", "__refresh__"]


def test_adapters_report_the_label_geometry_for_design_tools():
    from custom_components.escpos_printer.printer import ble_adapter
    from custom_components.escpos_printer.printer.config import BluetoothPrinterConfig

    def adapter(profile):
        config = BluetoothPrinterConfig(mac="AA:BB:CC:DD:EE:FF", ble_profile=profile)
        return ble_adapter.BlePrinterAdapter(config, profile)

    label = adapter(BlePrinterProfile(name="D11s", width=96, dialect="aiyin", label_rows=240))
    roll = adapter(BlePrinterProfile(name="Roll", width=384, dialect="lujiang"))
    assert (label.get_profile_pixel_width(), label.get_profile_label_height()) == (96, 240)
    assert (roll.get_profile_pixel_width(), roll.get_profile_label_height()) == (384, None)


def test_fichero_a4_profile_maps_the_density_range():
    """The A4 printer has five darkness levels, the label printers three."""
    profiles = get_ble_profiles()
    a4 = profiles["fichero_a4_6181"]
    assert (a4.width, a4.dialect, a4.max_density, a4.label_rows) == (1648, "fichero_a4", 4, 0)
    assert a4.matches_advertisement("FICHERO_6181_BLE")
    job = BleRasterJob(a4)
    job.set(density=8)
    assert job.density == 4
    job.set(density=4)
    assert job.density == 2
    label = BleRasterJob(profiles["fichero_label_d11s"])
    label.set(density=8)
    assert label.density == 2


class _BlueZ:
    """A BlueZ backend: the characteristic reports MTU 23 until it is acquired."""

    _mtu_size = None

    def __init__(self, error=None):
        self._error = error

    async def _acquire_mtu(self):
        if self._error is not None:
            raise self._error
        self._mtu_size = 500


def _fichero_a4_link(backend=None, max_write=20):
    """A link to a fake A4 printer, by default on BlueZ, and the payloads written to it."""
    char = SimpleNamespace(
        properties=["write-without-response"], max_write_without_response_size=max_write
    )
    client = AsyncMock()
    client._backend = backend or _BlueZ()
    link = BlePrinterLink(client, char, "FICHERO_6181_BLE")
    writes = []
    replies = {b"\x10\xff\x40": b"\x00", b"\x10\xff\x10\x00\x03": b"OK", _A4_STOP: b"\xaa"}

    async def send(_, payload, *, response):
        writes.append(bytes(payload))
        if payload == _A4_STOP:
            # Notices sent while printing do not end the job.
            link.received(char, bytearray(b"\xfb\x03"))
        if reply := replies.get(bytes(payload)):
            link.received(char, bytearray(reply))

    client.write_gatt_char.side_effect = send
    return link, writes


async def test_fichero_a4_prints_a_page_as_one_raster():
    """A long page goes out in one unpaced raster, followed by the feed command."""
    profile = get_ble_profiles()["fichero_a4_6181"]
    link, writes = _fichero_a4_link()
    job = BleRasterJob(profile)
    with Image.new("L", (profile.width, 300), 255) as image:
        image.paste(0, (0, 0, 400, 300))
        job.image(image)
    raster = job.raster()
    assert unpack("<HH", raster[4:8]) == (profile.width // 8, 300)

    with patch.object(ble_transport.asyncio, "sleep", new=AsyncMock()) as sleep:
        await link.print_job(profile, raster, job.paper_feed(), 3)

    setup = [
        b"\x10\xff\x40",
        b"\x10\xff\x10\x00\x03",
        b"\x10\xff\xfe\x01",
        bytes(12),
        b"\x10\xff\x10\x03\x01",
    ]
    # 160 rows (20 mm) clear the tear bar.
    finish = [b"\x10\xff\xf0\xa0\x00", _A4_STOP]
    chunks = writes[len(setup) : -len(finish)]
    assert writes == [*setup, *chunks, *finish]
    assert b"".join(chunks) == raster
    assert 20 < max(map(len, chunks)) <= 200
    # Only the commands are paced; raster chunks follow each other directly.
    assert sleep.await_args_list.count(((0.02,), {})) == len(setup) + len(finish)


def _raster_chunks(writes):
    """The packets of the raster, without the commands around it."""
    start = next(i for i, payload in enumerate(writes) if payload.startswith(b"\x1dv0"))
    return writes[start:-2]


async def test_fichero_a4_pauses_briefly_through_a_proxy():
    """A proxy gets a short pause after every packet, but data faster than it prints."""
    profile = get_ble_profiles()["fichero_a4_6181"]
    stride = profile.width // 8
    link, writes = _fichero_a4_link(backend=SimpleNamespace(), max_write=497)
    raster = b"\x1dv0\x00" + pack("<HH", stride, 300) + bytes(range(206)) * 300
    with patch.object(ble_transport.asyncio, "sleep", new=AsyncMock()) as sleep:
        await link.print_job(profile, raster, 0, None)

    chunks = _raster_chunks(writes)
    assert b"".join(chunks) == raster
    delay = ble_transport._A4_PROXY_DELAY
    assert sleep.await_args_list.count(((delay,), {})) == len(chunks)
    # It prints about 80 rows per second and must not run out of data.
    assert len(chunks[0]) / delay / stride > 100


@pytest.mark.parametrize("error", [BleakError("gone"), AssertionError("no MTU"), TimeoutError()])
async def test_fichero_a4_prints_without_the_real_mtu(error):
    """If BlueZ does not tell the MTU, the page goes out in small packets, still unpaced."""
    profile = get_ble_profiles()["fichero_a4_6181"]
    link, writes = _fichero_a4_link(backend=_BlueZ(error))
    raster = b"\x1dv0\x00" + pack("<HH", profile.width // 8, 30) + bytes(range(206)) * 30
    with patch.object(ble_transport.asyncio, "sleep", new=AsyncMock()) as sleep:
        await link.print_job(profile, raster, 0, None)

    chunks = _raster_chunks(writes)
    assert b"".join(chunks) == raster
    assert max(map(len, chunks)) == 20
    # One pause for each command, none for the raster.
    assert sleep.await_args_list.count(((0.02,), {})) == len(writes) - len(chunks)


async def test_fichero_a4_feeds_without_a_page():
    """A feed on its own moves the paper as far as asked."""
    profile = get_ble_profiles()["fichero_a4_6181"]
    link, writes = _fichero_a4_link()
    job = BleRasterJob(profile)
    job.ln(3)
    with patch.object(ble_transport.asyncio, "sleep", new=AsyncMock()):
        await link.print_job(profile, job.raster(), job.paper_feed(), None)
    assert writes[-2:] == [b"\x10\xff\xf0" + pack("<H", job.feed_dots), _A4_STOP]
    assert not any(payload.startswith(b"\x1dv0") for payload in writes)


async def test_fichero_a4_waits_longer_for_longer_pages():
    """The end of a page is acknowledged only once it is printed."""
    profile = get_ble_profiles()["fichero_a4_6181"]
    link, _ = _fichero_a4_link()
    timeouts = []
    request = link.request

    async def record(command, accepts, timeout=ble_transport._REPLY_TIMEOUT):
        if command == _A4_STOP:
            timeouts.append(timeout)
        return await request(command, accepts, timeout)

    header = b"\x1dv0\x00" + pack("<HH", profile.width // 8, 2400)
    with (
        patch.object(ble_transport.asyncio, "sleep", new=AsyncMock()),
        patch.object(link, "request", record),
    ):
        await link.print_job(profile, header + bytes(2400 * profile.width // 8), 0, None)
    # A full A4 page took 33 s on the printer.
    assert timeouts == [pytest.approx(140)]


@pytest.mark.parametrize(
    ("profile_key", "name", "model", "error"),
    [
        ("fichero_a4_6181", "FICHERO_6181_BLE", "A4", None),
        # The narrow label printer, chosen by mistake, answers the model query.
        ("fichero_a4_6181", "FICHERO_5836_BLE", "D11s", "ble_model_mismatch"),
        ("fichero_a4_6181", _MAC, "D11s", "ble_model_mismatch"),
        # The generic profile names no printer and still takes any.
        ("luckprinter_384", "Some printer", "XYZ", None),
    ],
)
async def test_setup_checks_the_name_when_the_profile_lists_no_models(
    profile_key, name, model, error
):
    """A model reply alone does not identify the A4 printer."""
    link = AsyncMock()
    link.advertised_name = name
    link.read_model.return_value = model

    @asynccontextmanager
    async def open_link(*args):
        yield link

    with (
        patch.object(ble_steps, "bluetooth_api", return_value=Mock()),
        patch.object(ble_steps, "open_ble_printer", open_link),
    ):
        result = await ble_steps.BleFlowMixin._probe_ble_model(
            SimpleNamespace(hass=None), _MAC, 1, get_ble_profiles()[profile_key]
        )
    assert result == error


async def test_fichero_a4_setup_without_model_reply(hass):  # type: ignore[no-untyped-def]
    """The A4 printer is recognised by its advertisement when it ignores the model query."""
    profiles = get_ble_profiles()
    api = Mock()
    api.async_last_service_info.return_value = None
    api.async_discovered_service_info.return_value = [
        SimpleNamespace(address=_MAC, name="FICHERO_6181_BLE", service_uuids=[])
    ]
    link = AsyncMock()
    link.advertised_name = "FICHERO_6181_BLE"
    link.read_model.side_effect = TimeoutError("No reply to BLE command 10 ff 20 f0")

    @asynccontextmanager
    async def open_link(*args):
        yield link

    with (
        patch.object(ble_steps, "bluetooth_api", return_value=api),
        patch.object(ble_steps, "open_ble_printer", open_link),
        patch.object(ble_adapter, "open_ble_printer", open_link),
    ):
        flow = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
        flow_id = flow["flow_id"]
        await hass.config_entries.flow.async_configure(
            flow_id, {CONF_CONNECTION_TYPE: "bluetooth_le"}
        )
        # A profile that names models still needs the reply.
        result = await hass.config_entries.flow.async_configure(
            flow_id, {"ble_profile": "fichero_label_d11s", "bt_mac": _MAC}
        )
        assert result["errors"] == {"base": "ble_cannot_connect"}
        result = await hass.config_entries.flow.async_configure(
            flow_id, {"ble_profile": "fichero_a4_6181", "bt_mac": _MAC}
        )
        assert result["type"] == "create_entry"
        assert result["title"] == profiles["fichero_a4_6181"].name
        await hass.async_block_till_done()
