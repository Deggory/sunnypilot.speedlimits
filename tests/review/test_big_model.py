"""Real panel HTTP and child process, with a fake Distill interpreter. No GPU, network or training."""
from __future__ import annotations

import hashlib
import io
import json
import shutil
import sqlite3
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from review_helpers import OTHER_ROUTE, ROUTE, RunningServer, json_of, make_report

from nnslr_tools import big_model as bm
from nnslr_tools import big_model_train as worker
from nnslr_tools import drive_review, job_progress, localized, panel
from nnslr_tools.manifest import sha256_of

SOURCE = next(iter(bm.CATALOG))
OPTIONS = {'big_task': 'tune', 'big_source': SOURCE, 'big_steps': '100', 'big_batch': '2', 'big_student': 'fresh'}
RUN = '/api/panel/run/train_big_model'
TUNED = '20261230-125500-train_big_model'
STUDENT = '20261230-125600-train_big_model'


def recording(root, route, index):
    folder = root / 'raw/routes' / route / str(index)
    track = localized.output_dir(root, route, index)
    for directory in (folder, track):
        directory.mkdir(parents=True)
    for name in ('fcamera.hevc', 'ecamera.hevc'):
        (folder / name).touch()
    for name in ('frame_info.safetensors', 'localizer.safetensors'):
        (track / name).touch()


def result(root, run, task, key):
    folder = root / 'big_model/runs' / run
    folder.mkdir(parents=True)
    artifact = folder / bm.OUTPUT[task]
    artifact.write_bytes(b'fixture')
    (folder / 'result.json').write_text(json.dumps({
        'task': task, 'base': SOURCE, 'source': key, 'steps': 100, 'batch': 2,
        'loss': 1.25, 'finished': '2026-12-30T12:57:00Z', 'sha256': sha256_of(artifact)}))
    return artifact


@pytest.fixture
def served(tmp_path, monkeypatch):
    data = tmp_path / 'data'
    make_report(data)
    repo = tmp_path / 'repo'
    (repo / 'helpers').mkdir(parents=True)
    for name in ('route_status.py', '1_prepare.sh', '3_train.sh', 'update.sh'):
        shutil.copy(Path(panel.REPO) / 'helpers' / name, repo / 'helpers' / name)
    distill = tmp_path / 'distill'
    monkeypatch.setenv('NNSLR_DISTILL_ROOT', str(distill))
    monkeypatch.setenv('COMMA_VIDEOS_DIR', str(tmp_path / 'no-videos'))
    python = distill / '.venv/bin/python'
    python.parent.mkdir(parents=True)
    python.write_text('#!/bin/sh\necho "fake $* gpu=$CUDA_VISIBLE_DEVICES index=$NNSLR_GPU_INDEX"\n'
                      'echo "== 1/3 Check =="\necho "== 2/3 Train =="\n'
                      'if [ "$HOLD_FAKE_WORKER" = 1 ]; then exec sleep 15; fi\necho "== 3/3 Save =="\n')
    python.chmod(0o755)
    (distill / 'supervised').mkdir()
    for name in ('dataset.py', 'train.py', 'big_model.py', 'onnx_helpers.py', 'model_for_inference.py', 'checkpoints.py', 'model.py'):
        (distill / 'supervised' / name).touch()
    monkeypatch.setattr(panel, '_gpu_lock_holders', lambda path=None: [])
    monkeypatch.setattr(panel.Panel, 'activities', lambda self: [])
    monkeypatch.setattr(panel.Panel, 'system', lambda self: {'gpus': [{'index': 0, 'processes': 1}, {'index': 1}]})
    server = RunningServer(data)
    server.app.panel = panel.Panel(data, repo=repo)
    db = drive_review.DriveReviewStore(data)
    with sqlite3.connect(db.path) as conn:
        for route, passive in ((ROUTE, True), (OTHER_ROUTE, False)):
            summary = json.dumps({'meta': {'car': {'passive': passive}}})
            conn.execute("INSERT INTO scans(route,state,summary) VALUES (?,'done',?)", (route, summary))
            for i in range(10):
                recording(data, route, i)
    try:
        yield server
    finally:
        server.close()


def test_inventory_excludes_assisted_drives_holdout_and_incomplete_segments(served, tmp_path):
    root = served.app.panel.root
    first = next(iter(bm.segments(root).values()))[0]
    (first / 'ecamera.hevc').unlink()
    status, _, body = served.request('GET', '/api/panel/big-model')
    data = json_of(body)
    assert status == 200 and data['segments'] == 8 and data['runs'] == []
    assert data['sources'][0]['key'] == SOURCE and bm.REVISION in data['sources'][0]['url']
    segments = bm.segments(root)
    worker.link_dataset(tmp_path / 'linked', segments)
    assert len(segments) == 8
    for key, (video, track) in segments.items():
        assert video.parent.name == ROUTE and hash(int(key, 16)) % 10
        linked = tmp_path / 'linked/data' / key
        assert (linked / 'fcamera.hevc').samefile(video / 'fcamera.hevc')
        assert (linked / 'localizer.safetensors').samefile(track / 'localizer.safetensors')


@pytest.mark.parametrize('task,source,student', [('tune', SOURCE, 'fresh'), ('distill', TUNED, STUDENT)])
def test_start_over_http_preserves_choices_and_reserves_one_gpu(served, task, source, student):
    service = served.app.panel
    result(service.root, TUNED, 'tune', SOURCE)
    result(service.root, STUDENT, 'distill', TUNED)
    assert bm.choices(service.root)['runs'][0]['source'] == TUNED
    body = {**OPTIONS, 'big_task': task, 'big_source': source, 'big_student': student}
    status, _, data = served.request('POST', RUN, body=body)
    assert status == 200, data
    job = json_of(data)['id']
    assert bm.JOB.fullmatch(job)
    deadline = time.monotonic() + 5
    while (record := service.jobs()[0])['state'] == 'running' and time.monotonic() < deadline:
        time.sleep(.02)
    assert record['state'] == 'ok' and record['gpus'] == [1]
    assert record['label'] == ('Fine-tune Impala v1.2' if task == 'tune' else 'Distill from Impala v1.2')
    assert f'fake -u -m nnslr_tools.big_model_train {source} {task} 100 2 {student} gpu=1 index=1' in service.log(job, 0)['text']


def test_no_defaults_or_arbitrary_paths_and_no_cpu_fallback(served, monkeypatch):
    for change in ({'big_source': '../runs'}, {'big_steps': 100}, {'big_task': 'other'}, {'dry': True},
                   {'big_batch': '0'}, {'big_steps': '100001'}, {'big_student': TUNED}, {'big_student': None}):
        assert served.request('POST', RUN, body={**OPTIONS, **change})[0] == 400
    assert served.request('POST', RUN, body={})[0] == 400
    assert served.request('POST', '/api/panel/run/train_brain', body=OPTIONS)[0] == 400
    for cards in ([], [{'index': 0, 'processes': 1}]):
        monkeypatch.setattr(panel.Panel, 'system', lambda self, gpus=cards: {'gpus': gpus})
        assert served.request('POST', RUN, body=OPTIONS)[0] == 409
    assert served.app.panel.jobs() == []


def test_stop_after_restart_and_no_second_launch(served, monkeypatch):
    monkeypatch.setenv('HOLD_FAKE_WORKER', '1')
    service = served.app.panel
    job = service.start('train_big_model', OPTIONS)['id']
    restart = panel.Panel(service.root, repo=service.repo)
    try:
        deadline = time.monotonic() + 4
        while '== 2/3' not in restart.log(job, 0)['text'] and time.monotonic() < deadline:
            time.sleep(.02)
        assert restart.jobs()[0]['stoppable']
        assert served.request('POST', RUN, body=OPTIONS)[0] == 409
        assert restart.stop(job)['stopping']
    finally:
        if service._group(job):
            service.stop(job)
    assert not bm.runs(service.root)


def test_download_pinned_verified_and_reused(tmp_path, monkeypatch):
    content = b'public weights'
    digest = hashlib.sha256(content).hexdigest()
    monkeypatch.setitem(bm.CATALOG, SOURCE, ('Fixture', digest))
    downloads = []
    progress = []

    def get(url, timeout):
        downloads.append(url)
        response = io.BytesIO(b'wrong' if len(downloads) == 1 else content)
        response.headers = {'Content-Length': str(len(content))}
        return response

    monkeypatch.setattr(worker.urllib.request, 'urlopen', get)
    monkeypatch.setattr(worker, 'report', lambda *args: progress.append(args))
    with pytest.raises(ValueError, match='Checksum'):
        worker.checkpoint(tmp_path, SOURCE, {})
    assert not list((tmp_path / 'big_model/sources').iterdir())
    path = worker.checkpoint(tmp_path, SOURCE, {})
    assert worker.checkpoint(tmp_path, SOURCE, {}) == path
    assert path.read_bytes() == content and progress[-1][1:3] == (len(content), len(content))
    assert downloads == [f'{bm.REPOSITORY}/resolve/{bm.REVISION}/{SOURCE}/big_driving_supercombo.onnx'] * 2


def test_corrupt_and_unfinished_results_cannot_supply_weights(tmp_path):
    artifact = result(tmp_path, TUNED, 'tune', SOURCE)
    assert worker.checkpoint(tmp_path, TUNED, bm.runs(tmp_path)) == artifact
    artifact.write_bytes(b'changed')
    with pytest.raises(ValueError, match='Checksum'):
        worker.checkpoint(tmp_path, TUNED, bm.runs(tmp_path))
    (artifact.parent / 'result.json').unlink()
    with pytest.raises(ValueError, match='finished'):
        bm.validate(tmp_path, {**OPTIONS, 'big_source': TUNED})


def test_worker_chains_fine_tune_and_distill_and_keeps_only_complete_artifacts(served, monkeypatch):
    root = served.app.panel.root
    (root / 'tmp').mkdir(exist_ok=True)
    monkeypatch.setenv('NNSLR_DATA_ROOT', str(root))
    monkeypatch.setattr(worker.signal, 'signal', lambda *_: None)
    cuda = SimpleNamespace(is_available=lambda: True, device_count=lambda: 1, set_device=lambda index: None)
    monkeypatch.setitem(sys.modules, 'torch', SimpleNamespace(cuda=cuda))
    monkeypatch.setitem(sys.modules, 'supervised.train', SimpleNamespace(
        write_run_info=lambda path, payload: path.write_text(json.dumps(payload))))
    cache = root / 'big_model/sources'
    cache.mkdir(parents=True)
    digest = hashlib.sha256(b'catalog').hexdigest()
    monkeypatch.setitem(bm.CATALOG, SOURCE, ('Fixture', digest))
    (cache / (digest + '.onnx')).write_bytes(b'catalog')
    inputs = []

    def fake_worker(directory, source, student, options, data):
        assert list((data / 'data').glob('*/fcamera.hevc'))
        inputs.append((source.read_bytes(), student.read_bytes() if student else None))
        task = options['big_task']
        (directory / bm.OUTPUT[task]).write_bytes(task.encode())
        if student:
            raise InterruptedError
        return 0.375

    def run(job, task, source, student='fresh'):
        monkeypatch.setenv('NNSLR_JOB_RECORD', str(root / 'logs/panel' / (job + '.json')))
        monkeypatch.setattr(sys, 'argv', ['worker', source, task, '42', '4', student])
        worker.main()

    monkeypatch.setattr(worker, 'train', fake_worker)
    run(TUNED, 'tune', SOURCE)
    run(STUDENT, 'distill', TUNED)
    with pytest.raises(InterruptedError):
        run('20261230-130000-train_big_model', 'distill', SOURCE, STUDENT)
    assert inputs == [(b'catalog', None), (b'tune', None), (b'catalog', b'distill')]
    results = bm.choices(root)['runs']
    assert [r['key'] for r in results] == [STUDENT, TUNED]
    assert results[0]['source'] == TUNED and results[0]['batch'] == 4 and results[0]['loss'] == .375
    assert not list((root / 'tmp').iterdir())


def test_worker_steps_are_progress_not_epochs():
    action = 'train_big_model'
    log = '== 1/3 Check ==\n== 2/3 Distill the student ==\n'
    progress = job_progress.progress(action, 'running', log)
    report = {'task': 'big_model', 'done': 10, 'total': 20, 'text': 'step 10/20 · loss 0.125'}
    live = job_progress.with_step_progress(progress, action, report)
    assert live['percent'] == 50 and live['step_progress']['text'] == report['text']
    assert job_progress.progress(action, 'running', log + '== 3/3 Save ==\n')['percent'] == 95
