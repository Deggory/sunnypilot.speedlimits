"""GPU worker for the panel. Run with openpilot.distill's Python and supervised package."""
from __future__ import annotations

import json
import math
import os
import signal
import sys
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from nnslr_tools import big_model as bm
from nnslr_tools.manifest import sha256_of
from nnslr_tools.progress import report


def verified(path: Path, digest: str) -> Path:
    if sha256_of(path) != digest:
        raise ValueError(f'Checksum mismatch for {path.name}.')
    return path


def checkpoint(root: Path, key: str, local: dict) -> Path:
    if key in local:
        run = local[key]
        return verified(root / 'big_model/runs' / key / bm.OUTPUT[run['task']], run['sha256'])
    _, digest = bm.CATALOG[key]
    path = root / 'big_model/sources' / (digest + '.onnx')
    if path.is_file():
        return verified(path, digest)
    path.parent.mkdir(parents=True, exist_ok=True)
    url = f'{bm.REPOSITORY}/resolve/{bm.REVISION}/{key}/{bm.OUTPUT["tune"]}'
    temporary = path.with_suffix('.part')
    try:
        with urllib.request.urlopen(url, timeout=90) as response, temporary.open('wb') as out:
            total = int(response.headers.get('Content-Length') or 0)
            while chunk := response.read(1024 * 1024):
                out.write(chunk)
                if total:
                    report('big_download', out.tell(), total, f'Downloading ONNX · {out.tell()/1e6:.0f} of {total/1e6:.0f} MB')
        verified(temporary, digest).replace(path)
    finally:
        temporary.unlink(missing_ok=True)
    return path


def link_dataset(directory: Path, segments: dict) -> None:
    """Present existing camera files and localizer outputs in Distill's data/<segment> layout."""
    for key, (videos, localized) in segments.items():
        folder = directory / 'data' / key
        folder.mkdir(parents=True)
        for name in ('fcamera.hevc', 'ecamera.hevc', 'localizer.safetensors', 'frame_info.safetensors'):
            source = (videos if name.endswith('.hevc') else localized) / name
            if not source.is_file():
                raise FileNotFoundError(f'{key}: {name} is offline. Reconnect the recording store.')
            (folder / name).symlink_to(source.absolute())


class EmptyBatch(Exception):
    """No sample in this segment fits the cameras after calibration augmentation."""


def decode_frames(path, index, wanted, **kwargs):
    """Distill warps from the comma four's 1344×760 intrinsics, including on HD drives."""
    import cv2
    from helpers.video_helpers import decode_frames as nvdec

    if not wanted:
        # Distill cannot reshape a target with zero rows and an inferred last dimension.
        raise EmptyBatch
    frames = nvdec(path, index, wanted, **kwargs)
    if Path(path).name == 'fcamera.hevc':
        for key, frame in frames.items():
            if frame.shape[:2] == (1520, 2688):
                frames[key] = cv2.resize(frame, (1344, 760), interpolation=cv2.INTER_AREA)
    return frames


def action_parameters(graph) -> set[str]:
    """Train the on-policy transformer and action head, never masks or other branches.

    Torch exports some linear weights under generated names. Identify them via the
    corresponding named bias on the following Add rather than a node number.
    """
    names = {value.name for value in graph.initializer}
    selected = {name for name in names if name.startswith('model.on_policy.') and name.endswith(('.weight', '.bias'))}
    producers = {out: node for node in graph.node for out in node.output}
    for node in graph.node:
        if node.op_type == 'Add' and any(name in selected and name.endswith('.bias') for name in node.input):
            for name in node.input:
                matmul = producers.get(name)
                if matmul and matmul.op_type == 'MatMul' and matmul.input[1] in names:
                    selected.add(matmul.input[1])
    if not any(name.endswith('.action.weight') for name in selected):
        raise ValueError('This model has no supported on-policy action head.')
    return selected


def dense_policy(policies):
    """Preserve spatial token selection inside the point policy on newer exports (Impala).

    Distill expands scalar time-token Gathers to all nine steps. A point head
    already runs once per step: its spatial Gather must remain per image.
    Gather([i]) + Squeeze is equivalent to Gather(i) and unambiguous to Distill.
    """
    import numpy as np
    from onnx import helper, numpy_helper
    from supervised.onnx_helpers import make_dense_queue

    graph = policies.graph
    constants = {t.name: t for t in graph.initializer}
    point = set()
    nodes = []
    for i, node in enumerate(graph.node):
        nodes.append(node)
        if node.name == 'last_feature' and node.op_type == 'Gather' and node.input[0] == 'features':
            point.update(node.output)
        elif point.intersection(node.input):
            point.update(node.output)
            if (node.op_type != 'Gather' or node.input[1] not in constants or constants[node.input[1]].dims
                    or not any(a.name == 'axis' and a.i == 1 for a in node.attribute)):
                continue
            name = f'_point_token_{i}'
            index = numpy_helper.to_array(constants[node.input[1]]).reshape(1)
            graph.initializer.extend([numpy_helper.from_array(index, name + '_index'),
                                      numpy_helper.from_array(np.asarray([1], dtype=np.int64), name + '_axis')])
            nodes.append(helper.make_node('Squeeze', [name, name + '_axis'], [node.output[0]]))
            node.input[1] = name + '_index'
            node.output[0] = name
    del graph.node[:]
    graph.node.extend(nodes)
    return make_dense_queue(policies)


def load_models(source: Path, student: Path | None, tune: bool):
    import onnx
    import torch
    from supervised.big_model import OnnxModule
    from supervised.checkpoints import model_weights, torch_load
    from supervised.model import Supercombo, SupercomboConfig, VisionConfig
    from supervised.model_for_inference import ORTSupercomboForInference
    from supervised.onnx_helpers import split_queue_supercombo

    original = onnx.load(source, load_external_data=False)
    try:
        vision, policies = split_queue_supercombo(original)
        policies = dense_policy(policies)
    except (KeyError, ValueError, IndexError, StopIteration) as exc:
        raise ValueError(f'This checkpoint is not compatible with Distill’s queue interface: {exc}') from exc
    del original
    teacher = ORTSupercomboForInference(vision, policies, providers=['CUDAExecutionProvider'])
    for session in (teacher.vision_session, teacher.policies_session):
        if 'CUDAExecutionProvider' not in session.get_providers():
            raise RuntimeError('ONNX Runtime could not load CUDA. A V100 is required.')
        session.disable_fallback()
    if ((teacher.history_len, teacher.temporal_len, teacher.feature_shape) != (9, 33, (32, 512))
            or any(tuple(i.shape[1:]) != (12, 128, 256) for i in teacher.vision_inputs.values())):
        raise ValueError('Incompatible history or feature shape for the Distill dataset.')
    if (teacher.policy_output_names != ('outputs',) or 'action' not in teacher.output_slices
            or 'hidden_state' not in teacher.output_slices):
        raise ValueError('Missing action or hidden state in the driving model outputs.')
    if tune:
        names = action_parameters(policies.graph)
        model = OnnxModule(policies)
        for key, param in model.params.items():
            param.requires_grad_(model.initializer_names[key] in names)
    else:
        model = Supercombo(SupercomboConfig(vision=VisionConfig(pretrained=student is None)))
        if student:
            model.load_state_dict(model_weights(torch_load(student)), strict=True)
    return teacher, model.to(torch.device('cuda', 0)).train()


def save_policy(source: Path, model, destination: Path) -> None:
    """Put just the learned weights back into the original streaming ONNX, not the dense training graph."""
    import numpy as np
    import onnx

    original = onnx.load(source, load_external_data=False)
    tensors = {t.name: t for t in original.graph.initializer}
    for key, param in model.params.items():
        if not param.requires_grad:
            continue
        name = model.initializer_names[key]
        tensor = tensors[name]
        value = param.detach().cpu().numpy().astype(onnx.helper.tensor_dtype_to_np_dtype(tensor.data_type))
        if list(value.shape) != list(tensor.dims) or not np.isfinite(value).all():
            raise ValueError(f'Invalid policy weight: {name}')
        tensor.CopyFrom(onnx.numpy_helper.from_array(value, name))
    onnx.checker.check_model(original)
    temporary = destination.with_suffix('.tmp')
    onnx.save(original, temporary)
    temporary.replace(destination)


def batch_loss(teacher, model, inputs, targets, *, tune: bool, check: bool):
    import torch
    import torch.nn.functional as F
    from supervised.dataset import prefill_supercombo_batch
    from supervised.model_for_inference import InputQueues
    from supervised.train import loss_fn, loss_weights_for

    queues = InputQueues.from_model(teacher, batch_size=len(inputs['img']))
    answer = prefill_supercombo_batch(teacher, queues, inputs)

    def gpu(items):
        return {name: torch.from_numpy(array).cuda() for name, array in items.items()}

    if tune:
        # The queue teacher exports the same visual tokens it feeds its policies.
        policy_inputs = {'features': answer['hidden_state'], 'desire_pulse': inputs['desire_pulse'],
                         'traffic_convention': inputs['traffic_convention'][:, -1], 'action_t': inputs['action_t'][:, -1]}
        prediction = model(**{name: x.float() for name, x in gpu(policy_inputs).items()})['outputs']
        action = prediction[..., teacher.output_slices['action']]
        reference = torch.from_numpy(answer['action']).cuda().float()
        if action.shape != reference.shape or action.shape[-1] != 4:
            raise ValueError('Unsupported action output layout.')
        if check:
            torch.testing.assert_close(action, reference, rtol=0.02, atol=0.02,
                                       msg='The trainable policy does not reproduce the ONNX actions.')
        # Distill's action target: [lateral acceleration, longitudinal acceleration].
        # Fit the latter to the drive, anchoring the other three channels to the teacher.
        reference[..., 1] = torch.from_numpy(targets['action'][..., 1]).cuda()
        return F.mse_loss(action, reference)
    with torch.autocast('cuda', dtype=torch.float16):
        loss, _ = loss_fn(model(gpu(inputs)), gpu(targets), gpu(answer), loss_weights_for(teacher))
    return loss


def train(directory: Path, source: Path, student: Path | None, options: dict, data: Path) -> float:
    import torch
    from supervised import dataset as distill_dataset
    from supervised.checkpoints import atomic_torch_save
    from supervised.dataset import Comma5kDataset, DatasetConfig

    # The worker owns this interpreter and reads the dataset in-process.
    distill_dataset.decode_frames = decode_frames
    task = options['big_task']
    tune = task == 'tune'
    steps = int(options['big_steps'])
    dataset = Comma5kDataset(DatasetConfig(str(data), batch_size=int(options['big_batch'])))
    if not dataset.segments:
        raise ValueError('No training segments in the Distill split.')
    batches = iter(dataset)
    teacher, model = load_models(source, student, tune)
    parameters = [p for p in model.parameters() if p.requires_grad]
    optimizer = torch.optim.AdamW(parameters, lr=1e-5 if tune else 3e-4, weight_decay=1e-3, fused=True)
    scaler = torch.amp.GradScaler('cuda', enabled=not tune)
    label = 'Fine-tune the action policy' if tune else 'Distill the student'
    print(f'== 2/3 {label} ==')
    step = empty = overflows = 0
    with (directory / 'metrics.jsonl').open('x') as metrics:
        while step < steps:
            try:
                inputs, targets = next(batches)
            except EmptyBatch:
                # The exception closes the dataset's generator. Start a new shuffled pass.
                batches = iter(dataset)
                inputs = None
            if inputs is None or not len(inputs['img']):
                empty += 1
                if empty >= len(dataset.segments):
                    raise ValueError('No usable camera pairs in the training segments.')
                continue
            empty = 0
            optimizer.zero_grad(set_to_none=True)
            loss = batch_loss(teacher, model, inputs, targets, tune=tune, check=step == 0)
            value = loss.item()
            if not math.isfinite(value):
                raise ValueError('Non-finite training loss.')
            scaler.scale(loss).backward()
            scaler.unscale_(optimizer)
            torch.nn.utils.clip_grad_norm_(parameters, 1.0, error_if_nonfinite=tune)
            scale = scaler.get_scale()
            scaler.step(optimizer)
            scaler.update()
            if scaler.get_scale() < scale:
                overflows += 1
                if overflows >= 20:
                    raise ValueError('Repeated gradient overflow.')
                continue
            overflows = 0
            step += 1
            print(json.dumps({'step': step, 'loss': value}), file=metrics, flush=True)
            text = f'{label} · step {step}/{steps} · loss {value:.5g}'
            report('big_model', step, steps, text)
            if step == 1 or step % 10 == 0 or step == steps:
                print(text)
    print('== 3/3 Save the weights ==')
    output = directory / bm.OUTPUT[task]
    if tune:
        save_policy(source, model, output)
    else:
        atomic_torch_save({name: p.detach().cpu() for name, p in model.state_dict().items()}, output)
    return value


def stop(signum, _frame):
    # Let the temporary dataset links and any partial download be cleaned up on Stop.
    raise SystemExit(128 + signum)


def main() -> None:
    import torch
    from supervised.train import write_run_info

    root = Path(os.environ['NNSLR_DATA_ROOT']).resolve()
    job = Path(os.environ['NNSLR_JOB_RECORD']).stem
    if not bm.JOB.fullmatch(job) or not torch.cuda.is_available() or torch.cuda.device_count() != 1:
        raise RuntimeError('Start from Training › Big Model with one free V100.')
    signal.signal(signal.SIGTERM, stop)
    torch.cuda.set_device(0)
    options = dict(zip(bm.OPTIONS, sys.argv[1:], strict=True))
    bm.validate(root, options)
    directory = root / 'big_model/runs' / job
    directory.mkdir(parents=True)
    local = bm.runs(root)
    key, task, student = options['big_source'], options['big_task'], options['big_student']
    base = local[key]['base'] if key in local else key
    print(f'== 1/3 Check {bm.CATALOG[base][0]} and the recordings ==')
    segments = bm.segments(root)
    if not segments:
        raise ValueError('No localized dashcam segments.')
    write_run_info(directory / 'run.json', {**options, 'segments': sorted(segments), 'revision': bm.REVISION,
                                            'source_sha256': local[key]['sha256'] if key in local else bm.CATALOG[key][1]})
    print(f'{task}: {key}, student: {student}, {len(segments)} segments, '
          f'{options["big_steps"]} steps, batch {options["big_batch"]}')
    with TemporaryDirectory(dir=root / 'tmp') as temp:
        link_dataset(Path(temp), segments)
        source = checkpoint(root, key, local)
        initial = checkpoint(root, student, local) if student != 'fresh' else None
        loss = train(directory, source, initial, options, Path(temp))
    write_run_info(directory / 'result.json', {
        'task': task, 'base': base, 'source': key, 'batch': int(options['big_batch']),
        'steps': int(options['big_steps']), 'loss': loss,
        'finished': datetime.now(UTC).isoformat(), 'sha256': sha256_of(directory / bm.OUTPUT[task])})


if __name__ == '__main__':
    main()
