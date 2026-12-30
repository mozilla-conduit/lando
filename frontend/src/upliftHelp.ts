/**
 * Content for the uplift help page. The nine assessment questions and the
 * status badges are not here: the server sends them, so they follow the models.
 */

export interface HelpSection {
    id: string;
    title: string;
}

export interface HelpQuestion {
    field: string;
    label: string;
}

export interface HelpOutcome {
    label: string;
    badge_class: string;
    icon: string;
    meaning: string;
    action: string;
}

export interface HelpData {
    sections: HelpSection[];
    questions: HelpQuestion[];
    outcomes: HelpOutcome[];
}

export interface Step {
    who: string;
    title: string;
    text: string;
    /** An aside explaining a term used in the step. */
    note?: { term: string; text: string };
}

export const STEPS: Step[] = [
    {
        who: "You",
        title: "Open the request form",
        text: "Open the stack in Lando: from the Phabricator revision use View stack in Lando, or swap the Phabricator domain for Lando's in the address. Log in, then choose Request Uplift at the bottom right. The form lists the revisions, the target trains, an option to let Hackbot try to fix conflicts, and the assessment questions.",
    },
    {
        who: "You",
        title: "Choose trains and answer the questions",
        text: "Pick a Firefox version to have Lando tick the matching train, or tick trains yourself. Fill in the assessment, then choose Create uplift request.",
        note: {
            term: "a train",
            text: "A release channel's repository, such as firefox-beta, firefox-release or firefox-esr140. Patches reach users by riding the trains, and an uplift lands a fix on a train ahead of its normal schedule. In Lando a train is a repository that requires approval, so the form offers only those and landing on one needs release manager approval. Picking a Firefox version ticks the matching trains for you. Train names start with firefox- and are not the same as the branch name; moz-phab uplift --list-trains lists them.",
        },
    },
    {
        who: "Lando",
        title: "Queue the request",
        text: "Lando saves your assessment and queues one job per train. Each train shows as Queued on the assessment.",
    },
    {
        who: "Lando worker",
        title: "Apply your patches",
        text: "The worker checks out the train and applies each revision in order. It cherry-picks the landed commit if it can, and otherwise applies the Phabricator diff. Then it runs the train's landing checks. If a patch conflicts, see the section on conflicts.",
    },
    {
        who: "Lando worker",
        title: "Create the uplift revisions",
        text: "The worker runs moz-phab uplift with your API token and puts your assessment answers on the new tip revision. The status becomes Created by Lando.",
    },
    {
        who: "Lando worker",
        title: "Push to Try and send email",
        text: "Unless disabled, Lando pushes the uplift to Try and emails you. A Try failure does not fail the uplift.",
        note: {
            term: "Try",
            text: "Mozilla's test-only repository. A push there runs the build and test jobs in CI without landing the patch anywhere permanent, so it shows whether the change breaks anything on the train. Nothing pushed to Try reaches mozilla-central or a release branch. Lando skips the push for commits that reference a private bug.",
        },
    },
    {
        who: "Release managers",
        title: "Review",
        text: "A bot adds Release Managers as reviewers. They review the uplift revision and your assessment in Phabricator and accept it or ask for changes. The request stays pending until one approves.",
    },
    {
        who: "Release manager",
        title: "Land it",
        text: "Once approved, the Release Manager lands the uplift. Lando blocks landing until release managers have accepted and, for a conflict resolved by Hackbot, until the AI change is approved.",
        note: {
            term: "Landing",
            text: "Taking a reviewed revision and pushing its commits into a repository's permanent history. Here that is the train repository, for example firefox-beta, so from then on the fix is part of that branch and ships with its next build. Lando applies the revision to the repository's current tip, runs the repository's checks, then pushes. Until a revision has landed it exists only in Phabricator.",
        },
    },
    {
        who: "Lando worker",
        title: "Update the bug",
        text: "After the push to the train, Lando sets the bug's Firefox status flag to fixed (unless the bug has leave-open) and removes checkin-needed from the whiteboard. If that fails you get an email, but the push stands.",
    },
];

/** What each question is asking, by model field name. */
export const QUESTION_HINTS: Record<string, { answer: string; hint: string }> = {
    user_impact: {
        answer: "Free text, required.",
        hint: "What happens to users if this is not taken on the train, and why it cannot wait for the next release.",
    },
    covered_by_testing: {
        answer: "Yes, No or Unknown. Starts as Yes.",
        hint: "Whether tests exercise the change.",
    },
    fix_verified_in_nightly: {
        answer: "Yes or No. Starts as Yes.",
        hint: "Whether the fix has been seen working in Nightly.",
    },
    needs_manual_qe_testing: {
        answer: "Yes or No. Starts as Yes.",
        hint: "Whether QE should test by hand. If Yes, the next question becomes required.",
    },
    qe_testing_reproduction_steps: {
        answer: "Free text, required only if the previous answer is Yes.",
        hint: "What QE should do to see the bug and the fix.",
    },
    risk_associated_with_patch: {
        answer: "Low, Medium or High. Starts as Low.",
        hint: "Your judgment of the chance of regressions.",
    },
    risk_level_explanation: {
        answer: "Free text, required.",
        hint: "Why you chose that level.",
    },
    string_changes: {
        answer: "Free text, required.",
        hint: "Whether user-visible strings change. Say so explicitly, even if the answer is none.",
    },
    is_android_affected: {
        answer: "Yes, No or Unknown. Starts as Yes.",
        hint: "Whether the change or the bug touches Android.",
    },
};

/** One node of the "what do I do now" decision tree. */
export interface HelpNode {
    question?: string;
    choices?: { label: string; to: string }[];
    /** A leaf: the headline, an explanation, and optional commands. */
    answer?: string;
    tone?: "good" | "warn" | "bad";
    text?: string;
    commands?: string;
}

export const CONFLICT_TREE: Record<string, HelpNode> = {
    start: {
        question: "How did you create the uplift?",
        choices: [
            { label: "With the Request Uplift form in Lando", to: "form" },
            { label: "With moz-phab uplift on my machine", to: "phab" },
        ],
    },
    form: {
        question: "What does the train's row show?",
        choices: [
            { label: "Queued, In progress or Hackbot resolving conflict", to: "wait" },
            { label: "Created by Lando", to: "done" },
            { label: "Merge conflict", to: "manual" },
            { label: "Failed or Cancelled", to: "fail" },
        ],
    },
    wait: {
        answer: "Wait.",
        tone: "good",
        text: "Lando retries temporary problems. Hackbot is checked every minute for up to 24 hours. You are emailed if it fails.",
    },
    done: {
        answer: "There is no conflict to deal with.",
        tone: "good",
        text: "The revisions were created. Wait for release manager approval. If Hackbot resolved a conflict, someone must first use Approve AI Change in Phabricator.",
    },
    fail: {
        answer: "Read the error on the row.",
        tone: "bad",
        text: "If it looks like a one-off, such as a network problem, request again. Otherwise ask for help.",
    },
    phab: {
        question: "What happened?",
        choices: [
            { label: "It created revisions", to: "link" },
            { label: "It hit a conflict and failed", to: "manual" },
            { label: "I cherry-picked and fixed it locally", to: "link" },
        ],
    },
    link: {
        answer: "Fill in the assessment on the tip revision.",
        tone: "warn",
        text: "Open the URL moz-phab prints, or open the uplift stack in Lando and choose Uplift Assessment in the Uplifts section. Do not submit the request form again: that creates a second set of revisions.",
    },
    manual: {
        answer: "Cherry-pick by hand, then upload with moz-phab.",
        tone: "bad",
        text: "In a clone of mozilla-firefox. Plain moz-phab uplift fails without recovery options on a conflict, so use --no-rebase. To update an existing uplift revision, the commit message must end with its Differential Revision line; to create a new one it must not contain that line. Either way, list the original revision as Original Revision. Do not use the request form again: that creates a second set of revisions.",
        commands: `git switch beta                # or esr140, etc., up to date with the branch head
git switch -c my-uplift
git cherry-pick <commit>       # or: moz-phab patch D<number>
# resolve conflicts, commit
moz-phab uplift --list-trains  # names start with firefox-, not the branch name
moz-phab uplift --no-rebase --train <train> <commit before first patch> <last commit>`,
    },
};

/** The section id a URL fragment names, or the first section if it names none. */
export function sectionFromHash(hash: string, sections: HelpSection[]): string {
    const id = hash.replace(/^#/, "");
    return sections.some((section) => section.id === id) ? id : sections[0].id;
}
