from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import pytest
from click.testing import CliRunner
from heim.cli import cli
from heim.integrations.aqara.client import AqaraClient
from heim.integrations.aqara.types import QueryResourceHistoryResult
from heim.integrations.common.backfill import fetch_page
from heim.integrations.netatmo.client import NetatmoClient
from heim.integrations.netatmo.types import MeasureBatch
from pytest_mock import MockerFixture


def test_aqara_backfill_paces_pages_and_windows(mocker: MockerFixture) -> None:
    mocker.patch("asyncpg.connect", return_value=mocker.AsyncMock())
    mocker.patch.object(
        AqaraClient, "get_account", return_value=SimpleNamespace(access_token="token")
    )
    mocker.patch(
        "heim.integrations.aqara.tasks.get_aqara_sensor",
        return_value=("sensor", "lumi.weather.v1", None),
    )
    save = mocker.patch("heim.integrations.aqara.tasks.save_measurements")
    sleep = mocker.patch("asyncio.sleep")
    point = {
        "timeStamp": datetime.now(UTC),
        "resourceId": "0.1.85",
        "value": 2000,
        "subjectId": "sensor",
    }
    fetch = mocker.patch.object(
        AqaraClient,
        "get_resource_history",
        side_effect=[
            QueryResourceHistoryResult.model_validate(
                {"data": [point], "scanId": "next"}
            ),
            httpx.ReadTimeout("timeout"),
            QueryResourceHistoryResult(data=[]),
            QueryResourceHistoryResult(data=[]),
        ],
    )

    result = CliRunner().invoke(
        cli,
        "aqara devices backfill -a 1 --sensor-id 1 --days 8",
        catch_exceptions=False,
    )

    assert result.exit_code == 0
    calls = fetch.await_args_list
    assert [c.kwargs["scan_id"] for c in calls] == [None, "next", "next", None]
    assert calls[1] == calls[2]
    assert calls[3].kwargs["to_time"] == calls[0].kwargs["from_time"]
    save.assert_awaited_once()
    page, retry, window = [c.args[0] for c in sleep.await_args_list]
    assert 0.5 <= page <= 2
    assert 1 <= retry <= 1.5
    assert 0.5 <= window <= 2


def test_netatmo_backfill_retries_only_the_failed_page(mocker: MockerFixture) -> None:
    mocker.patch("asyncpg.connect", return_value=mocker.AsyncMock())
    mocker.patch.object(
        NetatmoClient, "get_account", return_value=SimpleNamespace(access_token="token")
    )
    mocker.patch(
        "heim.integrations.netatmo.tasks.get_netatmo_sensor",
        return_value=("module", "station", "NAModule1", None),
    )
    save = mocker.patch("heim.integrations.netatmo.tasks.save_measurements")
    sleep = mocker.patch("asyncio.sleep")
    start = int(datetime.now(UTC).timestamp()) - 86400
    fetch = mocker.patch.object(
        NetatmoClient,
        "_api_request",
        side_effect=[
            [MeasureBatch(beg_time=start, step_time=60, value=[[20]] * 1024)],
            httpx.ConnectError("connection lost"),
            [MeasureBatch(beg_time=start + 1024 * 60, value=[[21]])],
        ],
    )

    result = CliRunner().invoke(
        cli, "netatmo devices backfill -a 1 --sensor-id 1", catch_exceptions=False
    )

    assert result.exit_code == 0
    first, second, retry = fetch.await_args_list
    assert first != second
    assert second.kwargs["params"]["date_begin"] == str(start + 1023 * 60 + 1)
    assert retry == second
    assert sleep.await_count == 2
    (saved,) = save.await_args_list
    assert len(saved.kwargs["values"]) == 1025


async def test_backfill_stops_after_three_retries(mocker: MockerFixture) -> None:
    sleep = mocker.patch("asyncio.sleep")
    request = mocker.AsyncMock(side_effect=httpx.ReadTimeout("timed out"))

    with pytest.raises(httpx.ReadTimeout):
        await fetch_page(True, request)

    assert request.await_count == 4
    assert sleep.await_count == 3
    for call, base in zip(sleep.await_args_list, (1, 2, 4), strict=True):
        assert base <= call.args[0] <= base + 0.5


@pytest.mark.parametrize(
    ("status", "retry_after", "delay"),
    [
        (429, "6", 6),
        (503, "Wed, 01 Jan 2025 00:00:08 GMT", 8),
        (503, "invalid", 1),
    ],
)
async def test_backfill_respects_retry_after(
    status: int, retry_after: str, delay: int, mocker: MockerFixture
) -> None:
    clock = mocker.patch("heim.integrations.common.backfill.datetime")
    clock.now.return_value = datetime(2025, 1, 1, tzinfo=UTC)
    sleep = mocker.patch("asyncio.sleep")
    response = httpx.Response(status, headers={"Retry-After": retry_after})
    error = httpx.HTTPStatusError(
        "busy", request=httpx.Request("GET", "https://example.org"), response=response
    )
    request = mocker.AsyncMock(side_effect=[error, "ok"])

    assert await fetch_page(True, request) == "ok"
    (wait,) = sleep.await_args_list
    assert delay <= wait.args[0] <= delay + 0.5


@pytest.mark.parametrize(
    ("backfill", "status", "headers"),
    [(False, 503, {}), (True, 400, {}), (True, 429, {"Retry-After": "120"})],
)
async def test_non_retryable_request(
    backfill: bool, status: int, headers: dict[str, str], mocker: MockerFixture
) -> None:
    sleep = mocker.patch("asyncio.sleep")
    error = httpx.HTTPStatusError(
        "failed",
        request=httpx.Request("GET", "https://example.org"),
        response=httpx.Response(status, headers=headers),
    )
    request = mocker.AsyncMock(side_effect=error)

    with pytest.raises(httpx.HTTPStatusError):
        await fetch_page(backfill, request)

    request.assert_awaited_once()
    sleep.assert_not_awaited()
