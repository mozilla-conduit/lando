"""
Tests for the PhabricatorClient
"""

import threading
import time
import unittest.mock as mock

import pytest
import requests
import requests_mock

from lando.api.tests.utils import phab_url
from lando.utils.phabricator import (
    PhabricatorAPIException,
    PhabricatorClient,
    call_conduit_in_parallel,
)

pytestmark = pytest.mark.usefixtures("docker_env_vars")


def test_ping_success(get_phab_client):
    phab = get_phab_client(api_key="api-key")
    with requests_mock.mock() as m:
        m.post(
            phab_url("conduit.ping"),
            status_code=200,
            json={"result": [], "error_code": None, "error_info": None},
        )
        phab.call_conduit("conduit.ping")
        assert m.called


def test_raise_exception_if_ping_encounters_connection_error(get_phab_client):
    phab = get_phab_client(api_key="api-key")
    with requests_mock.mock() as m:
        # Test with the generic ConnectionError, which is a superclass for
        # other connection error types.
        m.post(phab_url("conduit.ping"), exc=requests.ConnectionError)

        with pytest.raises(PhabricatorAPIException):
            phab.call_conduit("conduit.ping")
        assert m.called


def test_raise_exception_if_api_ping_times_out(get_phab_client):
    phab = get_phab_client(api_key="api-key")
    with requests_mock.mock() as m:
        # Test with the generic Timeout exception, which all other timeout
        # exceptions derive from.
        m.post(phab_url("conduit.ping"), exc=requests.Timeout)

        with pytest.raises(PhabricatorAPIException):
            phab.call_conduit("conduit.ping")
        assert m.called


def test_raise_exception_if_api_returns_error_json_response(get_phab_client):
    phab = get_phab_client(api_key="api-key")
    error_json = {
        "result": None,
        "error_code": "ERR-CONDUIT-CORE",
        "error_info": "BOOM",
    }

    with requests_mock.mock() as m:
        # Test with the generic Timeout exception, which all other timeout
        # exceptions derive from.
        m.post(phab_url("conduit.ping"), status_code=500, json=error_json)

        with pytest.raises(PhabricatorAPIException):
            phab.call_conduit("conduit.ping")
        assert m.called


def test_phabricator_exception(get_phab_client):
    """Ensures that the PhabricatorClient converts JSON errors from Phabricator
    into proper exceptions with the error_code and error_message in tact.
    """
    phab = get_phab_client(api_key="api-key")
    error = {
        "result": None,
        "error_code": "ERR-CONDUIT-CORE",
        "error_info": "The value for parameter 'blah' is not valid JSON.",
    }

    with requests_mock.mock() as m:
        m.post(phab_url("differential.query"), status_code=200, json=error)
        with pytest.raises(PhabricatorAPIException) as e_info:
            phab.call_conduit("differential.query", ids=["1"])[0]
        assert e_info.value.error_code == error["error_code"]
        assert e_info.value.error_info == error["error_info"]


@pytest.mark.parametrize(
    "limit",
    [100, 150, None],
)
def test_phabricator__call_conduit_collated(get_phab_client, monkeypatch, limit):
    phab = get_phab_client(api_key="api-key")
    mock_call_conduit = mock.MagicMock()

    first_batch = []
    second_batch = []
    for i in range(100):
        first_batch.append(f"batch-1-{i}")
        second_batch.append(f"batch-2-{i}")

    initial_result = {"data": first_batch.copy(), "cursor": {"after": 1234}}
    second_result = {"data": second_batch.copy(), "cursor": {}}

    mock_call_conduit.side_effect = [initial_result, second_result]
    monkeypatch.setattr(phab, "call_conduit", mock_call_conduit)
    if limit:
        test = phab.call_conduit_collated("conduit.some_method", limit=limit)
    else:
        test = phab.call_conduit_collated("conduit.some_method")

    if limit:
        assert len(test["data"]) == limit
        assert (
            test["data"][limit - 1] == (first_batch + second_batch)[:limit][limit - 1]
        )
    else:
        assert len(test["data"]) == 200
        assert test["data"][:100] == first_batch
        assert test["data"][100:] == second_batch


def test_call_conduit_in_parallel_runs_concurrently_in_order(get_phab_client):
    phab = get_phab_client(api_key="api-key")
    items = [1, 2, 3]
    barrier = threading.Barrier(len(items), timeout=5)
    clients = []

    def fn(client: PhabricatorClient, item: int) -> int:
        clients.append(client)
        barrier.wait()
        return item * 10

    assert call_conduit_in_parallel(phab, fn, items) == [10, 20, 30], (
        "Results should be returned in the same order as the items."
    )
    assert len({id(client) for client in clients}) == len(items), (
        "Each worker thread should use its own client."
    )
    assert all(
        client is not phab
        and client.url_base == phab.url_base
        and client.api_token == phab.api_token
        for client in clients
    ), "Worker clients should be copies of the given client."


def test_call_conduit_in_parallel_single_item_uses_given_client(get_phab_client):
    phab = get_phab_client(api_key="api-key")

    assert call_conduit_in_parallel(phab, lambda client, item: client, [1]) == [phab]
    assert call_conduit_in_parallel(phab, lambda client, item: client, []) == []


def test_call_conduit_in_parallel_raises_errors(get_phab_client):
    phab = get_phab_client(api_key="api-key")

    def fn(client: PhabricatorClient, item: int) -> int:
        if item == 2:
            raise PhabricatorAPIException("failed")
        return item

    with pytest.raises(PhabricatorAPIException):
        call_conduit_in_parallel(phab, fn, [1, 2, 3])


def test_call_conduit_in_parallel_limits_calls_per_process(
    get_phab_client, monkeypatch
):
    monkeypatch.setattr(
        "lando.utils.phabricator._parallel_conduit_slots", threading.BoundedSemaphore(2)
    )
    phab = get_phab_client(api_key="api-key")
    lock = threading.Lock()
    running = 0
    most_running = 0

    def fn(client: PhabricatorClient, item: int):
        nonlocal running, most_running
        with lock:
            running += 1
            most_running = max(most_running, running)
        time.sleep(0.05)
        with lock:
            running -= 1

    callers = [
        threading.Thread(target=call_conduit_in_parallel, args=(phab, fn, [1, 2, 3]))
        for _ in range(2)
    ]
    for caller in callers:
        caller.start()
    for caller in callers:
        caller.join()

    assert most_running == 2, (
        "Calls from all requests together should not exceed the process limit."
    )
