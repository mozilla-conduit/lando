"use strict";

import "@static_src/legacy/js/components/Stack";

// Render two assessment modals, each with the button that opens it.
function renderAssessmentModals() {
    document.body.innerHTML = `
        <div class="StackPage-stack"></div>
        <button class="assessment-modal-open" data-assessment-modal="12">Edit</button>
        <button class="assessment-modal-open" data-assessment-modal="new">Create</button>
        <div class="uplift-assessment-modal modal" data-assessment-modal="12">
            <button class="assessment-modal-close" type="button">Cancel</button>
        </div>
        <div class="uplift-assessment-modal modal" data-assessment-modal="new">
            <button class="assessment-modal-close" type="button">Cancel</button>
        </div>
    `;
    $(".StackPage-stack").stack();
}

// Return whether the assessment modal with the given id is open.
function isModalOpen(modalId) {
    return $(`.uplift-assessment-modal[data-assessment-modal="${modalId}"]`).hasClass(
        "is-active",
    );
}

// Render an uplift revision's actions, with "Request Uplift" inside "More".
function renderActions() {
    document.body.innerHTML = `
        <div class="StackPage-stack"></div>
        <div class="StackPage-actions">
            <div class="dropdown StackPage-moreActions">
                <button type="button" class="StackPage-moreActions-trigger" aria-expanded="false">More</button>
                <a class="dropdown-item uplift-request-open" href="#">Uplift to another train…</a>
            </div>
        </div>
        <div class="uplift-request-modal modal"></div>
    `;
    $(".StackPage-stack").stack();
}

describe("$.fn.stack assessment modals", () => {
    test("each button opens the modal it names", () => {
        renderAssessmentModals();

        $('.assessment-modal-open[data-assessment-modal="new"]').trigger("click");

        expect(isModalOpen("new"), "The named modal opens.").toBe(true);
        expect(isModalOpen("12"), "The other modal stays closed.").toBe(false);
    });

    test("cancelling closes only its own modal", () => {
        renderAssessmentModals();
        $(".assessment-modal-open").trigger("click");

        $(
            '.uplift-assessment-modal[data-assessment-modal="12"] .assessment-modal-close',
        ).trigger("click");

        expect(isModalOpen("12"), "The cancelled modal closes.").toBe(false);
        expect(isModalOpen("new"), "The other modal stays open.").toBe(true);
    });
});

describe("$.fn.stack actions", () => {
    test("`More` opens and closes its menu", () => {
        renderActions();

        $(".StackPage-moreActions-trigger").trigger("click");

        expect(
            $(".StackPage-moreActions").hasClass("is-active"),
            "The menu opens.",
        ).toBe(true);
        expect(
            $(".StackPage-moreActions-trigger").attr("aria-expanded"),
            "The trigger reports it is open.",
        ).toBe("true");

        $(document.body).trigger("click");

        expect(
            $(".StackPage-moreActions").hasClass("is-active"),
            "Clicking elsewhere closes the menu.",
        ).toBe(false);
    });

    test("only an open `More` menu listens for clicks elsewhere", () => {
        renderActions();
        let documentClickHandlers = () =>
            ($._data(document, "events")?.click ?? []).filter(
                (handler) => handler.namespace === "StackPage-moreActions",
            ).length;

        expect(documentClickHandlers(), "A closed menu does not listen.").toBe(0);

        $(".StackPage-moreActions-trigger").trigger("click");
        expect(documentClickHandlers(), "An open menu listens once.").toBe(1);

        $(".StackPage-moreActions-trigger").trigger("click");
        expect(
            $(".StackPage-moreActions").hasClass("is-active"),
            "Clicking `More` again closes the menu.",
        ).toBe(false);
        expect(documentClickHandlers(), "Closing stops the listening.").toBe(0);
    });

    test("uplifting from the menu opens the request modal", () => {
        renderActions();
        $(".StackPage-moreActions-trigger").trigger("click");

        let clickEvent = $.Event("click");
        $(".uplift-request-open").trigger(clickEvent);

        expect(clickEvent.isDefaultPrevented(), "The `#` link is not followed.").toBe(
            true,
        );
        expect(
            $(".uplift-request-modal").hasClass("is-active"),
            "The uplift request modal opens.",
        ).toBe(true);
        expect(
            $(".StackPage-moreActions").hasClass("is-active"),
            "The menu closes behind the modal.",
        ).toBe(false);
    });
});

// Render the uplift request form with its submit button.
function renderUpliftForm() {
    document.body.innerHTML = `
        <div class="StackPage-stack"></div>
        <div class="uplift-request-modal modal">
            <form action="/uplift/" method="post">
                <button class="button uplift-request-submit">Create uplift request</button>
            </form>
        </div>
    `;
    $(".StackPage-stack").stack();
}

// Render the uplift request form with a beta and an ESR train, next to an assessment
// modal whose Android question must be left alone.
function renderUpliftTrains() {
    document.body.innerHTML = `
        <div class="StackPage-stack"></div>
        <div class="uplift-request-modal modal">
            <form action="/uplift/" method="post">
                <p class="control"><input type="checkbox" name="repositories" value="firefox-beta"></p>
                <p class="control" data-esr><input type="checkbox" name="repositories" value="firefox-esr140"></p>
                <p class="control" data-esr><input type="checkbox" name="repositories" value="firefox-esr115"></p>
                <div class="field" data-android-question></div>
            </form>
        </div>
        <div class="uplift-assessment-modal modal">
            <div class="field" data-android-question></div>
        </div>
    `;
    $(".StackPage-stack").stack();
}

function tickTrain(value, checked) {
    $(`input[value="${value}"]`).prop("checked", checked).trigger("change");
}

function isAndroidQuestionHidden(container) {
    return $(`${container} [data-android-question]`).prop("hidden");
}

describe("$.fn.stack Android question", () => {
    test("is hidden only while every ticked train is an ESR one", () => {
        renderUpliftTrains();
        expect(
            isAndroidQuestionHidden(".uplift-request-modal"),
            "The question shows while no train is ticked.",
        ).toBe(false);

        tickTrain("firefox-esr140", true);
        expect(
            isAndroidQuestionHidden(".uplift-request-modal"),
            "The question hides for a lone ESR train.",
        ).toBe(true);

        tickTrain("firefox-esr115", true);
        expect(
            isAndroidQuestionHidden(".uplift-request-modal"),
            "The question stays hidden for several ESR trains.",
        ).toBe(true);

        tickTrain("firefox-beta", true);
        expect(
            isAndroidQuestionHidden(".uplift-request-modal"),
            "The question returns once a non-ESR train is ticked too.",
        ).toBe(false);

        tickTrain("firefox-beta", false);
        expect(
            isAndroidQuestionHidden(".uplift-request-modal"),
            "The question hides again when only ESR trains remain.",
        ).toBe(true);
    });

    test("is left alone in the assessment modals", () => {
        renderUpliftTrains();

        tickTrain("firefox-esr140", true);

        expect(
            isAndroidQuestionHidden(".uplift-assessment-modal"),
            "An assessment has no trains, so its question always shows.",
        ).toBe(false);
    });
});

describe("$.fn.stack uplift request form", () => {
    test("submitting disables the button so it can't be submitted twice", () => {
        renderUpliftForm();

        let firstSubmit = $.Event("submit");
        $(".uplift-request-modal form").triggerHandler(firstSubmit);

        expect(firstSubmit.isDefaultPrevented(), "The first submit goes through.").toBe(
            false,
        );
        expect(
            $(".uplift-request-submit").prop("disabled"),
            "The submit button is disabled after submitting.",
        ).toBe(true);
        expect(
            $(".uplift-request-submit").hasClass("is-loading"),
            "The submit button shows it is loading.",
        ).toBe(true);

        let secondSubmit = $.Event("submit");
        $(".uplift-request-modal form").triggerHandler(secondSubmit);

        expect(secondSubmit.isDefaultPrevented(), "The second submit is blocked.").toBe(
            true,
        );
    });

    test("restoring the page from the back-forward cache re-enables the button", () => {
        renderUpliftForm();
        $(".uplift-request-modal form").triggerHandler($.Event("submit"));

        window.dispatchEvent(new PageTransitionEvent("pageshow", { persisted: true }));

        expect(
            $(".uplift-request-submit").prop("disabled"),
            "The submit button is enabled again.",
        ).toBe(false);
        expect(
            $(".uplift-request-submit").hasClass("is-loading"),
            "The submit button no longer shows it is loading.",
        ).toBe(false);
    });
});
