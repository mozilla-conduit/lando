import { describe, it, expect, beforeEach } from "vitest";
import { mount } from "@vue/test-utils";
import UpliftHelp from "@/components/UpliftHelp.vue";
import { sectionFromHash, type HelpData } from "@/upliftHelp";

const DATA: HelpData = {
    sections: [
        { id: "overview", title: "Overview" },
        { id: "request", title: "Requesting an uplift" },
        { id: "assessment", title: "The assessment" },
        { id: "conflicts", title: "If the patch doesn't apply" },
        { id: "statuses", title: "Statuses" },
    ],
    questions: [
        { field: "user_impact", label: "User impact if declined/Reason for urgency" },
        {
            field: "risk_associated_with_patch",
            label: "Risk associated with taking this patch",
        },
    ],
    outcomes: [
        {
            label: "Merge conflict",
            badge_class: "Badge Badge--negative",
            icon: "fa-times",
            meaning: "The patch conflicts with the train.",
            action: "Resolve it by hand.",
        },
    ],
};

beforeEach(() => {
    window.location.hash = "";
});

describe("sectionFromHash", () => {
    it("names the section in the fragment", () => {
        expect(sectionFromHash("#assessment", DATA.sections)).toBe("assessment");
    });

    it("falls back to the first section", () => {
        expect(sectionFromHash("", DATA.sections)).toBe("overview");
        expect(sectionFromHash("#nonsense", DATA.sections)).toBe("overview");
    });
});

describe("UpliftHelp", () => {
    it("shows the overview by default", () => {
        const wrapper = mount(UpliftHelp, { props: { data: DATA } });
        expect(wrapper.text()).toContain("Before you start");
    });

    it("explains how moz-phab uplift reads its revision range", () => {
        const wrapper = mount(UpliftHelp, { props: { data: DATA } });
        const text = wrapper.text();
        expect(text).toContain("the first revision is the base and is not submitted");
        expect(text).toContain(
            "With Mercurial and Jujutsu, the first revision is submitted",
        );
        expect(wrapper.find("a[href*='submitting-an-uplift-request']").exists()).toBe(
            true,
        );
    });

    it("opens the section named in the URL fragment", () => {
        window.location.hash = "#statuses";
        const wrapper = mount(UpliftHelp, { props: { data: DATA } });
        expect(wrapper.text()).toContain("Merge conflict");
        expect(wrapper.find("li.is-active").text()).toBe("Statuses");
    });

    it("follows the fragment when it changes", async () => {
        const wrapper = mount(UpliftHelp, { props: { data: DATA } });
        window.location.hash = "#conflicts";
        window.dispatchEvent(new HashChangeEvent("hashchange"));
        await wrapper.vm.$nextTick();
        expect(wrapper.text()).toContain("How did you create the uplift?");
    });

    it("switches section and records it in the URL when a tab is chosen", async () => {
        const wrapper = mount(UpliftHelp, { props: { data: DATA } });
        await wrapper.findAll("a[role=tab]")[2].trigger("click");
        expect(window.location.hash).toBe("#assessment");
        expect(wrapper.text()).toContain("User impact if declined/Reason for urgency");
    });

    it("steps through the request workflow and explains Try", async () => {
        window.location.hash = "#request";
        const wrapper = mount(UpliftHelp, { props: { data: DATA } });
        expect(wrapper.text()).toContain("Step 1 of");
        for (let i = 0; i < 5; i++) {
            await wrapper
                .findAll("button")
                .find((b) => b.text() === "Next")!
                .trigger("click");
        }
        expect(wrapper.text()).toContain("What is Try?");
    });

    it("explains what a train is when choosing trains", async () => {
        window.location.hash = "#request";
        const wrapper = mount(UpliftHelp, { props: { data: DATA } });
        await wrapper.findAll(".UpliftHelp-steps button")[1].trigger("click");
        expect(wrapper.text()).toContain("Choose trains and answer the questions");
        expect(wrapper.text()).toContain("What is a train?");
        expect(wrapper.text()).toContain("firefox-beta");
    });

    it("shows what a question asks", async () => {
        window.location.hash = "#assessment";
        const wrapper = mount(UpliftHelp, { props: { data: DATA } });
        await wrapper.findAll(".UpliftHelp-steps button")[1].trigger("click");
        expect(wrapper.text()).toContain("Low, Medium or High. Starts as Low.");
    });

    it("walks the conflict helper to a manual resolution and back", async () => {
        window.location.hash = "#conflicts";
        const wrapper = mount(UpliftHelp, { props: { data: DATA } });
        const click = async (label: string) =>
            wrapper
                .findAll("button")
                .find((b) => b.text() === label)!
                .trigger("click");

        await click("With the Request Uplift form in Lando");
        await click("Merge conflict");
        expect(wrapper.text()).toContain("Cherry-pick by hand");
        expect(wrapper.find("pre").text()).toContain("--no-rebase");

        await click("Start over");
        expect(wrapper.text()).toContain("How did you create the uplift?");
    });
});
