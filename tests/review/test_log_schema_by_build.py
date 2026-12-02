"""Each comma log is read with the cereal of the build that wrote it (#162): speedVisionSP is ours and its slot of Event
moves when the car's branch takes sunnypilot's new services (25 Nov 2026: gpsLocationSP took @136, speedVisionSP went to
@137), so one pinned schema read the car's GPS as vision. Also: NaN is never a reading, and a command that opens the
drive database while the site scans does not mark the site's scan as interrupted.

Every log here is SYNTHETIC (test_drive_review.segment_log, the made-up schema of fixtures/drive_schema); no download.
"""
from __future__ import annotations

import io
import os
import shutil
import sqlite3
import sys
import urllib.error
from pathlib import Path

import pytest

pytest.importorskip('capnp')
pytest.importorskip('zstandard')

sys.path.insert(0, str(Path(__file__).parent))
from nnslr_tools import drive_episodes, drive_extract, drive_logs, drive_review  # noqa: E402
from test_drive_review import SCHEMA, segment_log  # noqa: E402

COMMIT = '0' * 40  # the build commit of segment_log's initData
D175 = 'd175ddc235134426a61680ef06c2ed47fa3270b9'


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv('HOME', str(tmp_path / 'home'))
    monkeypatch.setenv(drive_logs.SCHEMA_ENV, str(SCHEMA))  # the pinned car.capnp: the fixture's
    return tmp_path / 'home'


def fetcher(answers: dict, calls: list):
    def fetch(url: str) -> bytes:
        calls.append(url)
        answer = answers.get(url.rsplit('/cereal/', 1)[-1])
        if isinstance(answer, Exception):
            raise answer
        return answer
    return fetch


def not_found(name: str) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(name, 404, 'Not Found', {}, io.BytesIO())


def test_the_cereal_of_a_build_is_downloaded_once_at_its_commit(home):
    calls: list = []
    answers = {name: f'# {name}\n'.encode() for name in drive_logs.BUILD_FILES}
    folder = drive_logs.build_schema(D175, fetch=fetcher(answers, calls))
    assert folder == drive_logs.builds_dir() / D175
    assert sorted(url.split('/openpilot/', 1)[1] for url in calls) == sorted(
        f'{D175}/openpilot/cereal/{name}' for name in drive_logs.BUILD_FILES)
    assert all(url.startswith('https://raw.githubusercontent.com/cristianku/openpilot/') for url in calls)
    assert (folder / 'include' / 'c++.capnp').read_bytes() == b'# include/c++.capnp\n'
    assert (folder / 'car.capnp').read_bytes() == (SCHEMA / 'car.capnp').read_bytes()
    assert drive_logs.build_schema(D175, fetch=fetcher({}, calls)) == folder and len(calls) == 4


def test_a_build_not_on_github_is_remembered_and_a_network_failure_is_not(home):
    calls: list = []
    answers = {name: b'' for name in drive_logs.BUILD_FILES} | {'log.capnp': not_found('log.capnp')}
    assert drive_logs.build_schema(COMMIT, fetch=fetcher(answers, calls)) is None
    assert (drive_logs.builds_dir() / f'{COMMIT}.missing').is_file()
    assert drive_logs.build_schema(COMMIT, fetch=fetcher(answers, calls)) is None and len(calls) == 1

    other = '1' * 40
    answers = {'log.capnp': urllib.error.URLError('down')}
    with pytest.raises(drive_logs.DriveLogError) as raised:
        drive_logs.build_schema(other, fetch=fetcher(answers, calls))
    assert raised.value.reason == 'schema_download'
    assert not (drive_logs.builds_dir() / f'{other}.missing').exists()
    # Not a full commit (a log of another car says anything): never a URL, never a folder.
    for bad in ('d175ddc', '../' + '0' * 37, 'G' * 40, None):
        assert drive_logs.build_schema(bad, fetch=fetcher({}, calls)) is None
    assert len(calls) == 2


def test_a_log_is_read_with_its_builds_cereal_and_without_vision_when_there_is_none(tmp_path):
    log = tmp_path / 'rlog.zst'
    log.write_bytes(segment_log(0))
    builds = tmp_path / 'builds'
    builds.mkdir()
    assert drive_extract.extract(log, SCHEMA, SCHEMA, builds) == {'need_build': COMMIT}

    shutil.copytree(SCHEMA, builds / COMMIT)
    value = drive_extract.extract(log, SCHEMA, SCHEMA, builds)
    assert value['meta']['schema'] == {'commit': COMMIT, 'source': 'build'}
    assert value['counts'].get('speedVisionSP') and value['series'].get('vis_limit')

    shutil.rmtree(builds / COMMIT)
    (builds / f'{COMMIT}.missing').touch()
    value = drive_extract.extract(log, SCHEMA, SCHEMA, builds)
    assert value['meta']['schema'] == {'commit': COMMIT, 'source': 'no_build'}
    assert 'speedVisionSP' not in value['counts'] and 'vis_limit' not in value['series']
    assert value['series']['v_ego']  # the rest of the log is read

    value = drive_extract.extract(log, SCHEMA, SCHEMA)
    assert value['meta']['schema'] == {'commit': None, 'source': 'given'} and value['series'].get('vis_limit')


def test_only_the_misread_builds_are_read_again():
    def cached(commit, schema=None):
        meta = {'build': {'commit': commit}, drive_extract.SIGN_DIST_EXACT: drive_extract.SIGN_DIST_VERSION,
                drive_extract.MOTION_KEY: 1, drive_extract.SMART_KEY: 1, drive_extract.STANDSTILL_KEY: 1}
        if schema:
            meta[drive_extract.SCHEMA_KEY] = schema
        return {'meta': meta, 'counts': {'speedVisionSP': 250}, 'series': {'vis_limit': [[1, 50.0]]}}
    assert drive_logs.stale_extract(cached(D175))
    assert drive_logs.stale_extract(cached('3f8e615fcaf0484f4b2e1593db8366aa19dcd340'))
    assert not drive_logs.stale_extract(cached(D175, {'commit': D175, 'source': 'build'}))
    assert not drive_logs.stale_extract(cached('9956df053c7aa5332b972cf5e4f9cc1412c7dca9'))


def test_nan_is_never_a_reading():
    nan = float('nan')
    assert drive_extract._value(nan, 'num', 3.6) is None
    assert drive_extract._value(float('inf'), 'num', 1, True) is None
    assert drive_extract._value(20.0, 'num', 3.6) == 72.0
    assert drive_episodes._limit(nan) is None and drive_episodes._limit(80.4) == 80
    assert drive_episodes._set_speed(nan) is None and drive_episodes._set_speed(99.6) == 100


def test_a_second_store_does_not_interrupt_a_scan_its_process_runs(tmp_path):
    drive_review.DriveReviewStore(tmp_path)
    path = drive_review.db_path(tmp_path)
    with sqlite3.connect(path) as connection:
        connection.executemany("INSERT INTO scans (route, state, progress, owner_pid) VALUES (?, 'scanning', 0, ?)",
                               [('alive', os.getpid()), ('gone', 2 ** 22 + 12345), ('older', None)])
    drive_review.DriveReviewStore(tmp_path)
    with sqlite3.connect(path) as connection:
        states = dict(connection.execute('SELECT route, state FROM scans').fetchall())
    assert states == {'alive': 'scanning', 'gone': 'failed', 'older': 'failed'}
