/**
 * Entry point for the uplift widgets: the train selector, which mounts onto the
 * placeholder rendered in the uplift request modal, and the help guide. Each
 * element is absent on other pages, in which case that widget does nothing.
 */
import { createApp } from "vue";
import TrainSelector from "@/components/TrainSelector.vue";
import UpliftHelp from "@/components/UpliftHelp.vue";

const mountElement = document.querySelector<HTMLElement>("#uplift-train-selector");

if (mountElement?.dataset.trainApiUrl) {
    createApp(TrainSelector, { apiUrl: mountElement.dataset.trainApiUrl }).mount(
        mountElement,
    );
}

// The uplift help page mounts the guide, with the form and status content the
// server renders as JSON.
const helpElement = document.querySelector<HTMLElement>("#uplift-help");

if (helpElement?.dataset.help) {
    createApp(UpliftHelp, { data: JSON.parse(helpElement.dataset.help) }).mount(
        helpElement,
    );
}
