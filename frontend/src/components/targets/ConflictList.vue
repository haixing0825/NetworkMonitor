<script setup lang="ts">
import { computed } from "vue";
import type { Question } from "../../utils/identity";
import { CHECK_TYPE_LABELS } from "../../utils/status";

const props = defineProps<{ questions: Question[] }>();
/** question id -> chosen value; what is missing is the first choice */
const chosen = defineModel<Record<string, string>>({ required: true });

const valueOf = (question: Question) => chosen.value[question.id] ?? question.choices[0].value;
function choose(id: string, value: string): void {
  chosen.value = { ...chosen.value, [id]: value };
}
/** Only answers that mean the same for every line can be given to all at once. */
const forAll = computed(() => (props.questions[0]?.choices ?? []).filter((c) => !c.value.includes("\n")
  && props.questions.every((q) => q.choices.some((other) => other.value === c.value))));
function chooseAll(value: string): void {
  chosen.value = Object.fromEntries(props.questions.map((q) => [q.id, value]));
}
</script>

<template>
  <div class="conflicts">
    <div v-if="questions.length > 1" class="for-all">
      <span class="muted-text">全部设为</span>
      <button v-for="c in forAll" :key="c.value" type="button" class="link-btn" @click="chooseAll(c.value)">{{ c.label }}</button>
    </div>
    <ul>
      <li v-for="q in questions" :key="q.id" class="sheet-card" :data-question="q.id">
        <p class="who"><strong>{{ q.name }}</strong><span class="muted-text num">{{ q.address }} · {{ CHECK_TYPE_LABELS[q.check_type] ?? q.check_type }}</span></p>
        <p v-for="h in q.hints" :key="h" class="hint">{{ h }}</p>
        <select class="apple-select" :value="valueOf(q)" :aria-label="`${q.name} 的处理方式`" @change="choose(q.id, ($event.target as HTMLSelectElement).value)">
          <option v-for="c in q.choices" :key="c.value" :value="c.value">{{ c.label }}</option>
        </select>
      </li>
    </ul>
  </div>
</template>

<style scoped>
.conflicts ul { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 8px; }
.for-all { display: flex; flex-wrap: wrap; gap: 4px 12px; align-items: baseline; margin-bottom: 8px; font-size: 12.5px; }
.link-btn { border: 0; background: none; padding: 2px 0; color: var(--accent); font-size: 12.5px; cursor: pointer; }
.who { display: flex; flex-wrap: wrap; gap: 2px 10px; align-items: baseline; margin: 0; font-size: 13px; overflow-wrap: anywhere; }
.hint { margin: 4px 0 0; font-size: 12.5px; color: var(--ink-secondary); overflow-wrap: anywhere; }
li select { width: 100%; margin-top: 8px; }
</style>
