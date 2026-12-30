"""Prepare the selected Smart Speed Brain's set speeds, independently of Big Model training."""
from __future__ import annotations

import json
import math
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from nnslr_tools import big_model as bm
from nnslr_tools.manifest import sha256_of
from nnslr_tools.progress import report


def replay_cuts(drive, keys, held_out):
    """Do not carry a held-out camera sequence into a training prediction through the GRU."""
    cuts = set(drive['cuts'])
    previous_held = False
    for i, (frame, part) in enumerate(zip(drive['frames'], drive['partitions'], strict=True)):
        held = part in held_out or frame['segment'] not in keys
        if previous_held and not held:
            cuts.add(i)
        previous_held = held
    return cuts


def speed_rows(drive, predictions, ego, keys, excluded):
    """Join by decoded road frame, keeping the original dashboard target and its physical equivalent.

    `own_kph` and `ego` supply only the display offset. Neither one is the teacher.
    """
    rows = {}
    ticks = zip(drive['frames'], drive['partitions'], drive['speed_out'], predictions, drive['own_kph'], ego, strict=True)
    for frame, partition, reason, speed, dashboard, measured in ticks:
        key = keys.get(frame['segment'])
        if (not key or partition != 'train' or reason in excluded or frame['ns'] is None or not frame['present']
                or measured is None or not math.isfinite(measured) or not math.isfinite(dashboard)):
            continue
        if not 0 <= speed <= 200:
            raise ValueError('Invalid Smart Speed output.')
        target = max(0., float(speed) - (float(dashboard) - measured)) / 3.6 if speed else 0.
        rows.setdefault(key, []).append([int(frame['decoded']), int(frame['ns']), int(speed), target])
    return rows


def save(root: Path, run: str, digest: str, rows: dict, split: str, sign_networks: dict) -> None:
    """Publish a complete snapshot last; a stopped replay leaves the previous one usable."""
    if not rows:
        raise ValueError('No training frames shared by this Brain and the localized dashcam drives.')
    weights = root / 'runs' / run / bm.CHECKPOINT
    stamp = weights.stat().st_mtime_ns
    if sha256_of(weights) != digest:
        raise ValueError('Smart Speed weights changed during preparation.')
    folder = root / 'big_model/teachers' / run
    folder.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=folder) as tmp:
        path = Path(tmp) / 'targets.json'
        info = {'brain': run, 'brain_sha256': digest, 'split': split, 'sign_networks': sign_networks,
                'rate_hz': 4, 'segments': len(rows)}
        with path.open('w') as out:
            json.dump({**info, 'rows': rows}, out, separators=(',', ':'), allow_nan=False, sort_keys=True)
        checksum = sha256_of(path)
        path.replace(folder / (checksum + '.json'))
        ready = Path(tmp) / 'ready.json'
        ready.write_text(json.dumps({**info, 'sha256': checksum, 'weights_mtime': stamp}))
        ready.replace(folder / 'ready.json')


def prepare(root: Path, run: str, device) -> None:
    from nnslr_tools import brain_targets as bt
    from nnslr_tools import brain_train, drive_review, sign_networks
    from nnslr_tools.brain_export import load_brain

    print('== 1/3 Check the trained Brain and its inputs ==')
    info = bm.brain_info(root, run)
    folder = root / 'runs' / run
    weights = folder / bm.CHECKPOINT
    digest = sha256_of(weights)
    model, saved = load_brain(weights)
    if (saved['rate_hz'] != bt.RATE_HZ or 'map_limit' in saved['groups'] or list(saved['groups']) != info['groups']
            or saved['inputs_sha256'] not in (bt.inputs_sha256(), *bt.BRAIN_INPUTS.SAME_GROUPS)
            or saved['split'] != info['split_sha256'] or saved['split'] != bt.read_split(root)['sha256']
            or saved['epoch'] != info['kept']['epoch']):
        raise ValueError('This Brain has an incompatible input contract, epoch or training split.')
    model = model.to(device).eval()
    routes = set(json.loads((folder / 'routes.json').read_text()))
    keys = {}
    for key, (video, _) in bm.segments(root).items():
        route = video.parent.name
        if route in routes:
            keys.setdefault(route, {})[int(video.name)] = key
    if not keys:
        raise ValueError('No localized dashcam drives shared with this Brain.')
    store = drive_review.DriveReviewStore(root)
    networks = sign_networks.of_brain(root, info['sign_networks'])
    ego = {}

    def merged_of(route):
        merged = store.merged(route, keep=False)
        if merged:
            ego[route] = merged['series']['v_ego']
        return merged

    drives = bt.dataset(root, merged_of, sorted(keys), rate=bt.RATE_HZ, networks=networks,
                        other_road_boxes=bool(saved.get('other_road_boxes')))
    if not drives:
        raise ValueError('No shared drives with prepared Brain inputs.')
    # Replay the exact readings this checkpoint learnt from, not the currently installed reader.
    for drive in drives:
        drive['reader_current'] = drive['reader'] == saved['reader']
    bt.check_drives(drives)
    print(f'== 2/3 Replay {run} on {len(drives)} drives ==')
    pictures = (brain_train.BrainFrameStore(brain_train._pictures(root, drives, dry_run=False, log=print), device)
                if model.picture else None)
    rows = {}
    for number, drive in enumerate(drives, 1):
        route = drive['route']
        drive['cuts'] = replay_cuts(drive, keys[route], bt.HELD_OUT)
        drive['extra'] = bt.pack_inputs(drive['inputs'], tuple(saved['groups']), bt.brain_sizes(saved))
        said = brain_train.predict(model, drive, pictures, chunk=brain_train.CHUNK, device=device)
        rows.update(speed_rows(drive, said['kph'], bt._last_at(ego.pop(route), drive['ns']), keys[route],
                               {bt.BLOCKED_OUT, bt.NO_FRAME}))
        report('big_speeds', number, len(drives), f'Smart Speed · drive {number}/{len(drives)} · {len(rows)} segments')
    print(f'== 3/3 Save speeds for {len(rows)} segments ==')
    save(root, run, digest, rows, saved['split'], info['sign_networks'])


def main() -> None:
    import torch

    if not torch.cuda.is_available() or torch.cuda.device_count() != 1:
        raise RuntimeError('Prepare Smart Speed targets on one free V100.')
    run, = sys.argv[1:]
    prepare(Path(os.environ['NNSLR_DATA_ROOT']).resolve(), run, torch.device('cuda', 0))


if __name__ == '__main__':
    main()
