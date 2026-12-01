import { h } from "./dom.js";

export const ABOUT = {
  author: "Nikhil Lebaka",
  email: "nrlebaka@umass.edu",
  repo: "https://github.com/nikhillebaka/viz",
  issues: "https://github.com/nikhillebaka/viz/issues",
};

/**
 * Minimal footer carrying a single theme-blue "Feedback?" link that opens `#guide/about`.
 * @param {string} [extraClass]
 */
export function feedbackFooter(extraClass = "") {
  return h("footer", { class: ["app-foot", extraClass].filter(Boolean) },
    h("button", {
      type: "button",
      class: "c-link app-foot-link",
      onclick: () => import("../features/Guide.js")
        .then((m) => m.openGuide("about"))
        .catch((err) => console.error("viz: the Guide could not open", err)),
    }, "Feedback?"),
  );
}
