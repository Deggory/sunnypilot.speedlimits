<script setup lang="ts">
import {ref, watch} from 'vue';
import PickerSheet, {type PickerOption} from '../components/PickerSheet.vue';
import {readLocal, writeLocal} from '../review/dom';

// One row per published commaai/openpilot_driving_models checkpoint, newest first.
// Use the sunnypilot Chestnut catalog date, not the ONNX upload or rebuild time.
const models: PickerOption[] = [
  {title: 'Impala v1.2 · 16 Dec 2026', key: '0468a55e-bf03-45c9-a32e-e5d05f42b412/24576'},
  {title: 'Impala v1.1 · 14 Dec 2026', key: '3b61cf0d-354e-4e73-b2a1-2abb5df26500/24576'},
  {title: 'Impala · 8 Dec 2026', key: 'c5a2b4de-7dd6-407d-bb01-051c67e1716e/24576'},
  {title: 'Springbock · 8 Dec 2026', key: '96459b27-133d-440c-9c50-3eb0f95bcb58/32768'},
  {title: 'Warthog · 2 Dec 2026', key: 'f835f455-7196-4230-b07e-b2108db6ffb5/24576'},
  {title: 'Fairy Tale v1.1 · 20 Nov 2026', key: '3f1a78e6-9a79-4d85-b796-1cd573bd5a3a/32768'},
  {title: 'Fairy Tale · 18 Nov 2026', key: 'e0623b24-06b0-46e7-9f2b-79d38cfea203/32768'},
  {title: 'Light Speed 2 · 4 Nov 2026', key: 'ea2f516f-f758-42be-a245-913bb818a64f/32768'},
  {title: 'Light Speed v1.1 · 29 Oct 2026', key: 'f22b8b34-0983-4185-a453-a87b73798d61/16384'},
  {title: 'Train Track · 16 Oct 2026', key: '6b5b705f-4a05-4f30-9c37-9c51b8dc5ffc/12800'},
  {title: 'Mountain Dew v3 · 14 Oct 2026', key: '1365126a-e71e-4778-be00-8ab92dc82c09/12864'},
  {title: 'Mountain Dew · 10 Oct 2026', key: '8d736683-fed4-4e48-96fd-eae5d9d5bc56/12864'},
  {title: 'Cinque Terre v3 · 17 Sep 2026', key: 'f78ed37d-afad-4dbc-8050-40ea885eedde/12864'},
];
const storageKey = 'nnslr-big-model-checkpoint';
const saved = readLocal(storageKey, null);
const selected = ref(models.find(({key}) => key === saved)?.key ?? models[0]!.key);
watch(selected, key => writeLocal(storageKey, key));
</script>

<template>
  <section class="card role-card" id="train-big-model" data-role="big-model">
    <p class="role-what">Choose a Chestnut driving model with a public ONNX file. Dates are from the sunnypilot catalog.</p>
    <div class="cls-start">
      <PickerSheet v-model="selected" :options="models" label="Start from" id="train-big-model-start"/>
    </div>
    <a class="latest-row latest-link" :href="`https://huggingface.co/commaai/openpilot_driving_models/blob/main/${selected}/big_driving_supercombo.onnx`"
       target="_blank" rel="noopener noreferrer">
      <span class="latest-name">View ONNX on Hugging Face</span><span class="latest-chev" aria-hidden="true">↗</span>
    </a>
    <p class="latest-none">This browser remembers your selection. Big Model training is not available yet.</p>
  </section>
</template>
