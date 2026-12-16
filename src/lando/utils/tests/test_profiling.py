import multiprocessing
import multiprocessing.spawn
import os
import sys
import threading
import time
from unittest import mock

from mozsystemmonitor.basemonitor import BaseResourceMonitor

from lando.utils.phabricator import (
    PhabricatorClient,
    call_conduit_in_parallel,
    conduit_marker_text,
)
from lando.utils.profiling import marker, profile


def marker_texts(monitor: BaseResourceMonitor, name: str) -> list[str]:
    thread = monitor.as_profile()["threads"][0]
    markers = thread["markers"]
    return [
        data["text"]
        for marker_name, data in zip(markers["name"], markers["data"], strict=True)
        if thread["stringArray"][marker_name] == name
    ]


def test_marker_text_formatted_with_arguments():
    @marker("Lookup", "D{revision_id} {kind}")
    def lookup(revision_id: int, kind: str = "stack") -> int:
        return revision_id

    with profile() as monitor:
        assert lookup(5) == 5

    assert marker_texts(monitor, "Lookup") == ["D5 stack"]


def test_conduit_marker_text():
    assert (
        conduit_marker_text(
            "differential.diff.search",
            {
                "constraints": {"revisionPHIDs": ["PHID-DREV-1", "PHID-DREV-2"]},
                "attachments": {"commits": True},
                "limit": 100,
                "after": "100",
            },
        )
        == "differential.diff.search revisionPHIDs=2 next page"
    )
    assert (
        conduit_marker_text("differential.getrawdiff", {"diffID": 937})
        == "differential.getrawdiff diffID=937"
    )


def test_marker_not_recorded_outside_profile():
    text = mock.Mock(return_value="text")
    with mock.patch.object(BaseResourceMonitor, "record_marker") as record_marker:
        with marker("Outside", text):
            pass

    record_marker.assert_not_called()
    text.assert_not_called()


def test_marker_threads():
    def work(phab: PhabricatorClient, name: str):
        with marker(name):
            pass

    phab = PhabricatorClient("http://phabricator.test", "api-key")
    with profile() as monitor:
        other = threading.Thread(target=work, args=(phab, "Other"))
        other.start()
        other.join()
        call_conduit_in_parallel(phab, work, ["Worker", "Worker"])

    assert marker_texts(monitor, "Other") == [], (
        "Markers of threads outside the profiled context should not be recorded."
    )
    assert marker_texts(monitor, "Worker") == ["", ""], (
        "Markers of the workers of a profiled request should be recorded."
    )


def test_profiles_do_not_overlap():
    monitors = {}

    def record(name: str):
        with profile() as monitor:
            with marker(name):
                time.sleep(0.05)
        monitors[name] = monitor

    threads = [threading.Thread(target=record, args=(name,)) for name in "AB"]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert marker_texts(monitors["A"], "A") == [""]
    assert marker_texts(monitors["A"], "B") == []
    assert marker_texts(monitors["B"], "B") == [""]
    assert marker_texts(monitors["B"], "A") == []


def test_profile_starts_monitor_with_python():
    executable = multiprocessing.spawn.get_executable()
    multiprocessing.set_executable("/usr/local/bin/uwsgi")
    try:
        with profile():
            pass
        assert os.fsdecode(multiprocessing.spawn.get_executable()) == os.path.join(
            sys.exec_prefix, "bin", "python3"
        ), "Under uwsgi, the monitor process should be started with Python."
    finally:
        multiprocessing.set_executable(executable)
