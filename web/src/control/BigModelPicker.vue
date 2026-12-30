<script setup lang="ts">
import {computed, ref, watch} from 'vue';
import {api, messageOf} from '../common/api';
import {isoWhen, plural} from '../common/format';
import type {ActionOptions, ActionState, Job, PanelStatus} from '../common/panel-types';
import PickerSheet, {type PickerOption} from '../components/PickerSheet.vue';
import {readLocal, writeLocal} from '../review/dom';
import ActionList from './ActionList.vue';
import JobProgress from './JobProgress.vue';
import Segmented from './Segmented.vue';
import {JOB_STATE, startedWhen} from './jobs';

type Task = 'tune' | 'distill';
interface Result {
  key: string; title: string; task: Task; steps: number; loss: number; finished: string; source: string; batch: number;
}
interface Inventory {
  sources: (PickerOption & {url: string})[];
  segments: number;
  runs: Result[];
}
const props = defineProps<{status: PanelStatus | null; job: Job | null}>();
const emit = defineEmits<{run: [state: ActionState, options: ActionOptions]; stop: [job: Job]; details: [job: Job]}>();
const tasks = [{key: 'tune', label: 'Fine-tune'}, {key: 'distill', label: 'Distill'}] as const;
const batches = ['1', '2', '4', '8'].map(key => ({key, label: key}));
const task = ref<Task>('tune');
const batch = ref('4');
const steps = ref('1000');
const storageKey = 'nnslr-big-model-checkpoint';
const selected = ref(readLocal(storageKey, ''));
const student = ref('fresh');
const inventory = ref<Inventory | null>(null);
const error = ref('');
const running = computed(() => props.job?.state === 'running');
const sourceUrl = computed(() => inventory.value?.sources.find(row => row.key === selected.value)?.url);
function previous(kind: Task): PickerOption[] {
  return (inventory.value?.runs ?? []).filter(run => run.task === kind).map(run => ({
    key: run.key, title: run.title.split(' · ')[0] + ' · ' + isoWhen(run.finished),
    sub: plural(run.steps, 'step') + ' · loss ' + run.loss.toPrecision(4), badge: kind === 'tune' ? 'Fine-tuned' : 'Student',
  }));
}
const models = computed(() => [...previous('tune'), ...(inventory.value?.sources ?? [])]);
const students = computed(() => [{key: 'fresh', title: 'New student', sub: 'ConvNeXt Pico · ImageNet'}, ...previous('distill')]);
watch(selected, key => writeLocal(storageKey, key));
async function load(): Promise<void> {
  error.value = '';
  try {
    inventory.value = await api<Inventory>('/api/panel/big-model');
    if (!selected.value) selected.value = inventory.value.sources[0]!.key;
    if (!models.value.some(row => row.key === selected.value)) {
      selected.value = '';
      error.value = 'The selected model is no longer available. Reload to choose another.';
    }
    if (!students.value.some(row => row.key === student.value)) {
      student.value = 'fresh';
      error.value = 'The selected student is no longer available. Reload to choose another.';
    }
  } catch (e) {
    error.value = messageOf(e);
  }
}
watch(running, active => { if (!active) void load(); }, {immediate: true});

const invalid = computed(() => !/^[1-9]\d{0,5}$/.test(steps.value) || Number(steps.value) > 100000);
const actions = computed(() => {
  const state = props.status?.actions.train_big_model;
  if (!state || !props.status) return null;
  const reason = state.reason || (invalid.value ? 'Choose 1 to 100,000 steps' : !inventory.value?.segments
    ? 'Read the logs and localize dashcam drives with both camera recordings first' : '');
  const model = models.value.find(row => row.key === selected.value)?.title;
  const label = task.value === 'tune' ? `Fine-tune ${model}` : `Distill from ${model}`;
  return {...props.status.actions, train_big_model: {label, allowed: state.allowed && !reason, reason}};
});
function start(state: ActionState): void {
  emit('run', state, {big_source: selected.value, big_task: task.value, big_steps: steps.value,
    big_batch: batch.value, big_student: task.value === 'distill' ? student.value : 'fresh'});
}
function useResult(run: Result): void {
  task.value = run.task;
  selected.value = run.task === 'tune' ? run.key : run.source;
  student.value = run.task === 'distill' ? run.key : 'fresh';
  batch.value = String(run.batch);
  steps.value = String(run.steps);
}
</script>

<template>
  <section class="card role-card train-section" id="train-big-model" data-role="big-model">
    <p class="role-what">Fine-tune a Chestnut model’s action policy on your recorded acceleration, or use the model as a teacher for a smaller student.</p>
    <div class="train-slot">
      <JobProgress v-if="job && (running || job.state === 'failed')" :job="job"
                   @details="emit('details', $event)" @stop="emit('stop', $event)"/>
      <template v-if="!running">
        <p v-if="error" class="latest-none">{{ error }} <button class="link-button" @click="load">Try again</button></p>
        <p v-else-if="!inventory" class="latest-none">Checking models and dashcam drives…</p>
        <template v-else>
          <div class="cls-start">
            <PickerSheet v-model="selected" :options="models" :label="task === 'tune' ? 'Start from' : 'Teacher'" id="train-big-model-start"/>
          </div>
          <div class="seg-row"><Segmented v-model="task" :options="tasks" label="Training method"/>
            <label class="bc-pick"><span>Steps</span>
              <input id="train-big-model-steps" class="bc-epochs" type="text" inputmode="numeric" v-model.trim="steps"
                     :aria-invalid="invalid"/></label>
            <span class="bc-pick"><span>Batch size</span><Segmented v-model="batch" :options="batches" label="Batch size"/></span>
          </div>
          <div v-if="task === 'distill'" class="cls-start">
            <PickerSheet v-model="student" :options="students" label="Student · start from" id="train-big-model-student"/>
          </div>
          <p class="ts-from">{{ plural(inventory.segments, 'localized dashcam segment') }} in the training split · 9 steps at 5 Hz from both cameras.</p>
          <ActionList :actions="actions" :items="[['train_big_model', task === 'tune'
            ? 'Keep vision frozen and save a new ONNX.' : 'Learn from the teacher and the recorded drives. Save student weights.']]"
            @run="(_, state) => start(state)"/>
          <p v-if="job && job.state !== 'failed'" class="last-line">Last: {{ job.label }} · {{ startedWhen(job) }} · {{ JOB_STATE[job.state][0] }} ·
            <button class="link-button" @click="emit('details', job)">Details</button></p>
          <a v-if="sourceUrl" class="latest-row latest-link" :href="sourceUrl" target="_blank" rel="noopener noreferrer">
            <span class="latest-what latest-name">View ONNX on Hugging Face</span><span class="latest-chev" aria-hidden="true">↗</span>
          </a>
          <details v-if="inventory.runs.length" class="latest-row">
            <summary><span class="latest-what latest-name">Finished runs · {{ inventory.runs.length }}</span>
              <span class="latest-chev" aria-hidden="true">›</span></summary>
            <ul class="model-list">
              <li v-for="run in inventory.runs" :key="run.key" class="model-head">
                <span class="latest-what"><span class="latest-name">{{ run.task === 'tune' ? 'Fine-tuned' : 'Student from' }} {{ run.title.split(' · ')[0] }}</span>
                  <span class="latest-text">{{ isoWhen(run.finished) }} · {{ plural(run.steps, 'step') }} · batch {{ run.batch }} · last loss {{ run.loss.toPrecision(4) }}</span></span>
                <button class="btn small" :disabled="run.task === 'distill' && !models.some(m => m.key === run.source)"
                        @click="useResult(run)">Use weights</button>
              </li>
            </ul>
          </details>
        </template>
      </template>
    </div>
  </section>
</template>
