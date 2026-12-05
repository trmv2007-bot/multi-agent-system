/* The answer: markdown from the vendored renderer, with citation chips.
 *
 * The text is a model's, so it goes through `AGXMarkdown.renderBlocks`, which
 * escapes its input and sanitises its own output. The only markup this file
 * adds is a `<button>` per `[c_...]` marker; its id comes from the trace and
 * matches `c_` plus 26 Crockford characters, and its label is built from a
 * fixed vocabulary plus the claim's own text, escaped.
 *
 * The marker is replaced by a NUL-delimited placeholder before rendering, so
 * the markdown parser cannot touch it, and swapped for the button afterwards.
 * A claim with no verdict is rendered as *checking*, never as support: the
 * chip is dashed and muted, and its label says so.
 */

import { mark, verdictWord } from "./format.js";

const MARKER = /\[(c_[0-9A-HJKMNP-TV-Z]{26})\]/g;
const PLACEHOLDER = /\u0000(\d+)\u0000/g;
const ATTR_ESCAPE = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" };

function escapeAttr(text) {
  return String(text).replace(/[&<>"]/g, (char) => ATTR_ESCAPE[char]);
}

function chipLabel(number, claim) {
  const state = claim?.state ?? "unvalidated";
  const text = claim?.text ? `: ${claim.text}` : "";
  if (state === "unvalidated") return `Evidence ${number}, checking${text}`;
  if (state === "contradicted") return `Evidence ${number}, contradicted and not evidence${text}`;
  return `Evidence ${number}, ${verdictWord(state)}${text}`;
}

export class AnswerView {
  constructor(root, { onOpenClaim } = {}) {
    this.root = root;
    this.onOpenClaim = onOpenClaim ?? (() => {});
    this.claims = new Map();
    this.ids = [];
    this.blocks = [];
    this.nodes = [];
    this.selected = null;
    this.text = "";
    this.plain = !globalThis.AGXMarkdown;

    this.root.addEventListener("click", (event) => {
      const button = event.target.closest?.("button.cite");
      if (!button) return;
      this.onOpenClaim(button.dataset.claim);
    });
  }

  clear() {
    this.text = "";
    this.ids = [];
    this.blocks = [];
    this.nodes = [];
    this.selected = null;
    this.root.replaceChildren();
  }

  setClaims(claims) {
    this.claims = claims;
    this.refreshChips();
  }

  setSelected(claimId) {
    this.selected = claimId;
    this.refreshChips();
  }

  setText(text) {
    if (text === this.text) return;
    this.text = text;
    this.render();
  }

  render() {
    if (this.plain) {
      this.root.textContent = this.text;
      return;
    }
    const ids = [];
    const prepared = this.text.replace(MARKER, (_whole, claimId) => {
      let index = ids.indexOf(claimId);
      if (index < 0) {
        ids.push(claimId);
        index = ids.length - 1;
      }
      return `\u0000${index}\u0000`;
    });
    let blocks;
    try {
      blocks = globalThis.AGXMarkdown.renderBlocks(prepared).map((html) => this.chipify(html, ids));
    } catch (error) {
      console.error("dashboard: markdown render failed", error); // eslint-disable-line no-console
      this.root.textContent = this.text;
      return;
    }
    this.ids = ids;
    if (blocks.length < this.blocks.length) {
      this.root.replaceChildren();
      this.nodes = [];
      this.blocks = [];
    }
    blocks.forEach((html, index) => {
      if (this.blocks[index] === html) return;
      const holder = document.createElement("div");
      holder.innerHTML = html;
      const node = holder.firstElementChild ?? holder;
      const existing = this.nodes[index];
      if (existing && existing.parentNode === this.root) existing.replaceWith(node);
      else this.root.appendChild(node);
      this.nodes[index] = node;
    });
    this.blocks = blocks;
    this.refreshChips();
  }

  chipify(html, ids) {
    return html.replace(PLACEHOLDER, (_whole, raw) => {
      const index = Number(raw);
      const claimId = ids[index];
      if (!claimId) return "";
      const claim = this.claims.get(claimId);
      const state = claim?.state ?? "unvalidated";
      const number = index + 1;
      return (
        `<button class="cite" type="button" data-claim="${claimId}" data-state="${state}"` +
        ` aria-label="${escapeAttr(chipLabel(number, claim))}">${number}</button>`
      );
    });
  }

  refreshChips() {
    const buttons = this.root.querySelectorAll("button.cite");
    for (const button of buttons) {
      const claimId = button.dataset.claim;
      const claim = this.claims.get(claimId);
      const state = claim?.state ?? "unvalidated";
      const number = this.ids.indexOf(claimId) + 1 || Number(button.textContent);
      if (button.dataset.state !== state) button.dataset.state = state;
      const label = chipLabel(number, claim);
      if (button.getAttribute("aria-label") !== label) button.setAttribute("aria-label", label);
      const title = `${mark(state)} ${state === "unvalidated" ? "checking evidence" : verdictWord(state)}`;
      if (button.title !== title) button.title = title;
      if (claimId === this.selected) button.setAttribute("aria-current", "true");
      else button.removeAttribute("aria-current");
    }
  }

  /** The chips in reading order, for keyboard navigation. */
  chipNodes() {
    return Array.from(this.root.querySelectorAll("button.cite"));
  }
}
