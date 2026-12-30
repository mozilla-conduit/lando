<script setup lang="ts">
import { ref, computed, onMounted, onUnmounted, nextTick } from "vue";
import {
    STEPS,
    QUESTION_HINTS,
    CONFLICT_TREE,
    sectionFromHash,
    type HelpData,
} from "@/upliftHelp";

const props = defineProps<{ data: HelpData }>();

/** The section shown. It follows the URL fragment, so help links can aim at one. */
const current = ref(sectionFromHash(window.location.hash, props.data.sections));

function select(id: string): void {
    current.value = id;
    window.history.replaceState(null, "", `#${id}`);
}

function onHashChange(): void {
    current.value = sectionFromHash(window.location.hash, props.data.sections);
}

onMounted(() => {
    window.addEventListener("hashchange", onHashChange);
    // A link such as `/uplift/help/#assessment` shows the tab; bring it into view too.
    if (window.location.hash) {
        nextTick(() =>
            document.getElementById("uplift-help")?.scrollIntoView({ block: "start" }),
        );
    }
});
onUnmounted(() => window.removeEventListener("hashchange", onHashChange));

/* Request walkthrough. */
const stepIndex = ref(0);
const step = computed(() => STEPS[stepIndex.value]);

/* Assessment questions. */
const questionIndex = ref(0);
const question = computed(() => props.data.questions[questionIndex.value]);
const questionHint = computed(() => QUESTION_HINTS[question.value.field]);

/* Conflict helper: the nodes visited so far. */
const trail = ref<string[]>(["start"]);
const node = computed(() => CONFLICT_TREE[trail.value[trail.value.length - 1]]);
</script>

<template>
    <div class="UpliftHelp">
        <div class="tabs is-boxed" role="tablist" aria-label="Uplift guide sections">
            <ul>
                <li
                    v-for="section in data.sections"
                    :key="section.id"
                    :class="{ 'is-active': current === section.id }"
                >
                    <a
                        role="tab"
                        :href="`#${section.id}`"
                        :aria-selected="current === section.id"
                        @click.prevent="select(section.id)"
                        >{{ section.title }}</a
                    >
                </li>
            </ul>
        </div>

        <section v-if="current === 'overview'" class="content" aria-label="Overview">
            <h2>Before you start</h2>
            <ul>
                <li>
                    The patch is a Phabricator revision, and its tip revision has a bug
                    number.
                </li>
                <li>
                    You are logged in to Lando and have added your Phabricator API
                    token: choose your name at the top right and paste it. If there is
                    no Request Uplift button, the token is missing or has expired.
                </li>
                <li>You know which train, such as firefox-beta, you are targeting.</li>
                <li>
                    You can answer the assessment questions, which release managers
                    read.
                </li>
            </ul>
            <h2>Two ways to create an uplift</h2>
            <table class="table is-fullwidth">
                <thead>
                    <tr>
                        <th></th>
                        <th>Lando</th>
                        <th>moz-phab uplift</th>
                    </tr>
                </thead>
                <tbody>
                    <tr>
                        <th>Use it when</th>
                        <td>
                            The revisions are straightforward and need no local change
                            or testing.
                        </td>
                        <td>
                            You want to apply and test locally first, or conflicts are
                            likely.
                        </td>
                    </tr>
                    <tr>
                        <th>On a conflict</th>
                        <td>You get an email with steps. Hackbot may try first.</td>
                        <td>
                            Plain moz-phab uplift fails with no recovery options.
                            Cherry-pick by hand and use --no-rebase.
                        </td>
                    </tr>
                    <tr>
                        <th>Afterwards</th>
                        <td>Lando creates the Phabricator uplift revisions.</td>
                        <td>
                            Open the URL printed at the end, then fill in the
                            assessment.
                        </td>
                    </tr>
                </tbody>
            </table>
            <p>
                Always use moz-phab uplift, never moz-phab submit, for uplifts. Either
                way you finish by completing the assessment on the tip of the stack,
                which asks Release Management to review.
            </p>
            <p>
                moz-phab uplift reads its revision range like moz-phab submit. With Git,
                the first revision is the base and is not submitted:
                <code>moz-phab uplift origin/autoland my-branch --train beta</code>
                submits the commits after origin/autoland. With Mercurial and Jujutsu,
                the first revision is submitted:
                <code>moz-phab uplift first_rev last_rev --train beta</code>. See the
                <a
                    href="https://github.com/mozilla-conduit/review#submitting-an-uplift-request"
                    rel="noopener"
                    >moz-phab README</a
                >.
            </p>
        </section>

        <section
            v-else-if="current === 'request'"
            class="content"
            aria-label="Requesting an uplift"
        >
            <h2>The workflow in Lando, step by step</h2>
            <div class="columns">
                <div class="column is-two-fifths">
                    <div class="UpliftHelp-steps" role="list">
                        <div
                            v-for="(s, i) in STEPS"
                            :key="s.title"
                            role="listitem"
                            class="mb-1"
                        >
                            <button
                                class="button is-fullwidth is-justify-content-flex-start"
                                :class="{ 'is-link is-light': i === stepIndex }"
                                :aria-current="i === stepIndex ? 'step' : undefined"
                                @click="stepIndex = i"
                            >
                                {{ i + 1 }}. {{ s.title }}
                            </button>
                        </div>
                    </div>
                </div>
                <div class="column box" aria-live="polite">
                    <h3>{{ step.title }}</h3>
                    <p class="has-text-grey">{{ step.who }}</p>
                    <p>{{ step.text }}</p>
                    <article v-if="step.note" class="message is-info">
                        <div class="message-body">
                            <strong>What is {{ step.note.term }}?</strong>
                            {{ step.note.text }}
                        </div>
                    </article>
                    <div class="buttons">
                        <button
                            class="button"
                            :disabled="stepIndex === 0"
                            @click="stepIndex--"
                        >
                            Back
                        </button>
                        <button
                            class="button"
                            :disabled="stepIndex === STEPS.length - 1"
                            @click="stepIndex++"
                        >
                            Next
                        </button>
                        <span class="has-text-grey"
                            >Step {{ stepIndex + 1 }} of {{ STEPS.length }}</span
                        >
                    </div>
                </div>
            </div>
        </section>

        <section
            v-else-if="current === 'assessment'"
            class="content"
            aria-label="The assessment"
        >
            <h2>The assessment</h2>
            <p>
                The request form asks these questions. The answers are stored as an
                assessment for the bug and sent to Phabricator on the uplift revision.
                Editing an assessment updates every revision linked to it, and a
                revision carries at most one.
            </p>
            <div class="columns">
                <div class="column is-two-fifths">
                    <div class="UpliftHelp-steps" role="list">
                        <div
                            v-for="(q, i) in data.questions"
                            :key="q.field"
                            role="listitem"
                            class="mb-1"
                        >
                            <button
                                class="button is-fullwidth is-justify-content-flex-start"
                                :class="{ 'is-link is-light': i === questionIndex }"
                                :aria-pressed="i === questionIndex"
                                @click="questionIndex = i"
                            >
                                {{ i + 1 }}. {{ q.label }}
                            </button>
                        </div>
                    </div>
                </div>
                <div class="column box" aria-live="polite">
                    <h3>{{ question.label }}</h3>
                    <template v-if="questionHint">
                        <p>
                            <span class="tag">{{ questionHint.answer }}</span>
                        </p>
                        <p>{{ questionHint.hint }}</p>
                    </template>
                </div>
            </div>
            <p>
                Some questions start with an answer already selected. Check each one
                rather than leaving the default.
            </p>
        </section>

        <section
            v-else-if="current === 'conflicts'"
            class="content"
            aria-label="If the patch doesn't apply"
        >
            <h2>If the patch doesn't apply</h2>
            <div class="box" aria-live="polite">
                <template v-if="node.question">
                    <p class="has-text-weight-bold">{{ node.question }}</p>
                    <div class="buttons">
                        <button
                            v-for="choice in node.choices"
                            :key="choice.label"
                            class="button"
                            @click="trail.push(choice.to)"
                        >
                            {{ choice.label }}
                        </button>
                    </div>
                </template>
                <template v-else>
                    <p
                        class="title is-5"
                        :class="{
                            'has-text-success': node.tone === 'good',
                            'has-text-warning-dark': node.tone === 'warn',
                            'has-text-danger': node.tone === 'bad',
                        }"
                    >
                        {{ node.answer }}
                    </p>
                    <p>{{ node.text }}</p>
                    <pre v-if="node.commands">{{ node.commands }}</pre>
                </template>
                <div v-if="trail.length > 1" class="buttons">
                    <button class="button" @click="trail.pop()">Back</button>
                    <button class="button" @click="trail = ['start']">
                        Start over
                    </button>
                </div>
            </div>
        </section>

        <section
            v-else-if="current === 'statuses'"
            class="content"
            aria-label="Statuses"
        >
            <h2>What the statuses mean</h2>
            <p>Each train row on an assessment shows one badge.</p>
            <table class="table is-fullwidth">
                <thead>
                    <tr>
                        <th>Badge</th>
                        <th>Meaning</th>
                        <th>What to do</th>
                    </tr>
                </thead>
                <tbody>
                    <tr v-for="outcome in data.outcomes" :key="outcome.label">
                        <td>
                            <span :class="outcome.badge_class">
                                <i
                                    class="fa"
                                    :class="outcome.icon"
                                    aria-hidden="true"
                                ></i>
                                {{ outcome.label }}
                            </span>
                        </td>
                        <td>{{ outcome.meaning }}</td>
                        <td>{{ outcome.action }}</td>
                    </tr>
                </tbody>
            </table>
        </section>
    </div>
</template>
