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
 *
 * A `single_source` figure gets a quiet dot, not a warning colour: one source
 * is the normal state of a figure here, and marking it is information a reader
 * can use, not an error. The answer's own final line says how many there were.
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
  const source = claim?.corroboration === "single_source" ? ", single source" : "";
  if (state === "unvalidated") return `Evidence ${number}, checking${source}${text}`;
  if (state === "contradicted") {
    return `Evidence ${number}, contradicted and not evidence${source}${text}`;
  }
  return `Evidence ${number}, ${verdictWord(state)}${source}${text}`;
}

function corroborationTitle(claim) {
  if (claim?.corroboration !== "single_source") return "";
  if (claim?.breadth?.outcome === "no_new_sources") {
    return "a second source was searched for and not found";
  }
  return "one captured source supports this figure";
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
    this.conflicts = [];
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

  /** The disagreement groups the run detected, with how the answer handled them. */
  setConflicts(conflicts) {
    this.conflicts = Array.isArray(conflicts) ? conflicts : [];
    this.markConflicts();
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
    this.markConflicts();
  }

  chipify(html, ids) {
    return html.replace(PLACEHOLDER, (_whole, raw) => {
      const index = Number(raw);
      const claimId = ids[index];
      if (!claimId) return "";
      const claim = this.claims.get(claimId);
      const state = claim?.state ?? "unvalidated";
      const number = index + 1;
      const corroboration = claim?.corroboration ? ` data-corroboration="${claim.corroboration}"` : "";
      return (
        `<button class="cite" type="button" data-claim="${claimId}" data-state="${state}"${corroboration}` +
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
      const corroboration = claim?.corroboration ?? "";
      if (button.dataset.corroboration !== corroboration) {
        if (corroboration) button.dataset.corroboration = corroboration;
        else delete button.dataset.corroboration;
      }
      const label = chipLabel(number, claim);
      if (button.getAttribute("aria-label") !== label) button.setAttribute("aria-label", label);
      const source = corroborationTitle(claim);
      const title = `${mark(state)} ${state === "unvalidated" ? "checking evidence" : verdictWord(state)}${source ? `, ${source}` : ""}`;
      if (button.title !== title) button.title = title;
      if (claimId === this.selected) button.setAttribute("aria-current", "true");
      else button.removeAttribute("aria-current");
    }
  }

  /** Badge the paragraph that presents both sides of a disagreement.
   *
   * A group is only marked when the answer `presented` it: two or more of the
   * group's claims are cited in the same block. A block is the sentence for a
   * one-sentence paragraph and the whole paragraph otherwise; the badge says
   * the sentence presents a disagreement, not that the page picked a side.
   */
  markConflicts() {
    for (const badge of this.root.querySelectorAll(".conflict-badge")) badge.remove();
    for (const block of this.root.querySelectorAll(".answer__conflict")) {
      block.classList.remove("answer__conflict");
    }
    const groups = Array.isArray(this.conflicts) ? this.conflicts : [];
    const presented = groups.filter(
      (group) => group.handling === "presented" && Array.isArray(group.claim_ids) && group.claim_ids.length > 1,
    );
    if (!presented.length) return;
    const buttons = Array.from(this.root.querySelectorAll("button.cite"));
    for (const group of presented) {
      const wanted = new Set(group.claim_ids);
      const seen = new Map();
      for (const button of buttons) {
        if (!wanted.has(button.dataset.claim)) continue;
        const block =
          button.closest("p, li, h1, h2, h3, h4, h5, h6, blockquote, td") ?? button.parentElement;
        if (!block) continue;
        if (!seen.has(block)) seen.set(block, new Set());
        seen.get(block).add(button.dataset.claim);
      }
      for (const [block, claims] of seen) {
        if (claims.size < 2) continue;
        block.classList.add("answer__conflict");
        const badge = document.createElement("span");
        badge.className = "conflict-badge";
        badge.textContent = "sources disagree";
        const values = (group.values ?? []).map((value) => value.display).join(" vs ");
        const sides = group.kind === "qualitative_contradiction" ? "Both statements are shown" : "Both values are shown";
        badge.title = `This sentence presents a disagreement${values ? `: ${values}` : ""}. ${sides}; neither is picked as correct.`;
        block.prepend(badge);
      }
    }
  }

  /** The chips in reading order, for keyboard navigation. */
  chipNodes() {
    return Array.from(this.root.querySelectorAll("button.cite"));
  }
}
