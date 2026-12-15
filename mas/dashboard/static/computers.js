/* The computer tab: one run's screen, its actions, and the budget left.
 *
 * A computer run is a different shape from a research run: no answer, no
 * claims, no sources. It has a capture, an ordered audit of actions and a
 * budget, and while it is live it is driving the machine this page is open on.
 * That last fact gets a red banner that cannot be missed.
 *
 * The rule from phase 5 still holds: the stream changes the model, and a render
 * reads the model. Every action row is built from `action.requested` and
 * completed by `action.completed`, so the same list appears for a live run and
 * for a reloaded finished one (which seeds the model from /actions instead).
 */

const OUTCOME_MARK = {
  ok: "✓",
  refused: "✕",
  unsupported: "–",
  failed: "✕",
  requested: "·",
};

const OUTCOME_WORD = {
  ok: "done",
  refused: "refused",
  unsupported: "unsupported",
  failed: "failed",
  requested: "requested",
};

export const STOP_SENTENCES = {
  done: "The model said the task was finished.",
  budget: "The action limit was reached before the task finished, so the run stopped.",
  cancelled: "The run was cancelled; the action in flight was allowed to finish.",
  refused: "An action was refused (the screen changed, or it was not safe), so the run stopped.",
  unsupported: "This machine has no usable desktop backend for that action.",
  observation_limit: "The model kept answering without acting or finishing, so the run stopped.",
  empty_decision: "The model returned a decision with no action and did not say done, so the run stopped.",
  error: "An action failed, so the run stopped.",
};

function node(tag, className, text) {
  const created = document.createElement(tag);
  if (className) created.className = className;
  if (text !== undefined) created.textContent = text;
  return created;
}

export function emptyComputer(runId) {
  return {
    runId,
    allowed: false,
    capture: null,
    captures: [],
    actions: [],
    decision: null,
    finish: null,
    budget: null,
    models: [],
    loaded: false,
  };
}

function noteModel(models, payload) {
  if (payload?.role !== "computer") return;
  const provider = payload.provider ?? "";
  const name = payload.model ?? "";
  if (!name) return;
  let row = models.find((item) => item.provider === provider && item.model === name);
  if (!row) {
    row = { role: "computer", provider, model: name, calls: 0 };
    models.push(row);
  }
  row.calls += 1;
}

function modelLabel(models) {
  if (!models?.length) return "";
  const names = [];
  for (const item of models) {
    if (item.model && !names.includes(item.model)) names.push(item.model);
  }
  return names.join(" → ");
}

function actionRow(index) {
  return {
    index,
    action: "",
    target: "",
    x: null,
    y: null,
    status: "requested",
    ok: null,
    outcome: null,
    error: null,
    duration_ms: null,
  };
}

function upsert(model, index) {
  let row = model.actions.find((item) => item.index === index);
  if (!row) {
    row = actionRow(index);
    model.actions.push(row);
    model.actions.sort((left, right) => left.index - right.index);
  }
  return row;
}

export function applyComputerEvent(model, event) {
  const payload = event?.payload ?? {};
  switch (event?.kind) {
    case "computer.capture":
      model.capture = {
        name: payload.name ?? "",
        width: payload.width ?? 0,
        height: payload.height ?? 0,
        bytes: payload.bytes ?? 0,
        sha256: payload.sha256 ?? "",
        url: `/runs/${encodeURIComponent(model.runId)}/captures/${encodeURIComponent(payload.name ?? "")}`,
      };
      if (!model.captures.some((item) => item.name === model.capture.name)) {
        model.captures.push(model.capture);
      }
      break;
    case "model.response":
      noteModel(model.models, payload);
      break;
    case "computer.decision":
      model.decision = payload;
      break;
    case "action.requested": {
      const row = upsert(model, Number(payload.index ?? 0));
      Object.assign(row, {
        action: payload.action ?? row.action,
        target: payload.target ?? "",
        x: payload.x ?? null,
        y: payload.y ?? null,
        status: "requested",
      });
      break;
    }
    case "action.completed": {
      const row = upsert(model, Number(payload.index ?? 0));
      Object.assign(row, {
        action: payload.action ?? row.action,
        target: payload.target ?? row.target,
        status: "completed",
        ok: Boolean(payload.ok),
        outcome: payload.outcome ?? "failed",
        error: payload.error ?? null,
        duration_ms: payload.duration_ms ?? 0,
      });
      break;
    }
    case "computer.finish":
      model.finish = payload;
      model.budget = {
        max: Number(payload.budget ?? 0),
        used: Number(payload.actions ?? 0),
        remaining: Math.max(0, Number(payload.budget ?? 0) - Number(payload.actions ?? 0)),
      };
      break;
    default:
      break;
  }
}

export function computerFromActions(payload, state) {
  const model = emptyComputer(payload.run_id ?? state?.run_id ?? "");
  model.allowed = Boolean(payload.allowed ?? state?.allow_computer);
  model.actions = (payload.actions ?? []).map((item) => ({
    index: item.index,
    action: item.action,
    target: item.target,
    x: item.x,
    y: item.y,
    status: item.status,
    ok: item.ok,
    outcome: item.outcome,
    error: item.error,
    duration_ms: item.duration_ms,
  }));
  model.captures = payload.captures ?? [];
  model.capture = model.captures.length ? model.captures[model.captures.length - 1] : null;
  model.finish = payload.finish ?? null;
  model.budget = payload.budget ?? null;
  model.models = payload.models ?? [];
  model.loaded = true;
  return model;
}

function budgetModel(run) {
  const model = run.computer;
  if (!model) return null;
  if (model.budget) return model.budget;
  const max = Number(run.state?.computer_max_actions ?? 0);
  const used = model.actions.filter((item) => item.outcome === "ok").length;
  return { max, used, remaining: Math.max(0, max - used) };
}

function outcomeOf(row) {
  if (row.status === "requested") return "requested";
  return row.outcome ?? (row.ok ? "ok" : "failed");
}

function actionWords(name) {
  return {
    "mouse.click": "click",
    "mouse.move": "move",
    "keyboard.type": "type",
    "keyboard.key": "key",
    scroll: "scroll",
    "window.focus": "focus",
  }[name] ?? name;
}

export class ComputerView {
  constructor({ root, banner, bannerText, cancel, image, meta, budget, meter, list, stop, empty }) {
    this.root = root;
    this.banner = banner;
    this.bannerText = bannerText;
    this.cancel = cancel;
    this.image = image;
    this.meta = meta;
    this.budget = budget;
    this.meter = meter;
    this.list = list;
    this.stop = stop;
    this.empty = empty;
    this._signature = "";
    this._cancelShown = false;
  }

  render(run) {
    const model = run.mode === "computer" ? run.computer : null;
    this.root.hidden = !model;
    if (!model) {
      this._signature = "";
      return;
    }
    const signature = JSON.stringify([
      run.live,
      run.status,
      model.capture?.name,
      model.actions,
      model.finish,
      model.budget,
      model.models,
      model.allowed,
    ]);
    if (signature === this._signature) return;
    this._signature = signature;

    const live = Boolean(run.live) && run.status !== "failed" && run.status !== "cancelled";
    const showBanner = live && model.allowed;
    if (showBanner && !this._cancelShown) {
      this.cancel.textContent = "Cancel this run";
      this.cancel.disabled = false;
    }
    this._cancelShown = showBanner;
    this.banner.hidden = !showBanner;
    this.bannerText.textContent = showBanner
      ? "Driving this PC. This run can move the mouse and type. Press Escape on the machine, or Cancel here, to stop it."
      : "";
    this.cancel.hidden = !showBanner;

    if (model.capture) {
      this.image.src = model.capture.url;
      this.image.alt = `Latest capture, ${model.capture.name}`;
      this.image.hidden = false;
      this.meta.textContent = `${model.capture.name} · ${model.capture.width}×${model.capture.height} · ${Math.round((model.capture.bytes ?? 0) / 1024)} KB`;
    } else {
      this.image.hidden = true;
      this.image.removeAttribute("src");
      this.meta.textContent = live ? "Waiting for the first capture…" : "No capture was taken.";
    }

    const budget = budgetModel(run);
    this.empty.hidden = model.actions.length > 0;
    if (budget) {
      const label = modelLabel(model.models);
      this.budget.textContent =
        `${budget.used} of ${budget.max} actions used · ${budget.remaining} left` +
        (label ? ` · model ${label}` : "");
      const pct = budget.max > 0 ? Math.min(100, Math.round((budget.used / budget.max) * 100)) : 0;
      this.meter.style.width = `${pct}%`;
      this.meter.dataset.tone = pct >= 100 ? "bad" : pct >= 66 ? "warn" : "ok";
    } else {
      this.budget.textContent = "";
      this.meter.style.width = "0%";
    }

    this.list.replaceChildren();
    for (const row of model.actions) {
      const item = node("li", "computer__action");
      item.dataset.outcome = outcomeOf(row);
      const number = node("span", "computer__action-num", String(row.index));
      const what = node("span", "computer__action-what");
      what.append(
        node("b", "", actionWords(row.action)),
        document.createTextNode(row.target ? ` ${row.target}` : ""),
      );
      if (row.x !== null && row.y !== null) {
        what.append(node("span", "computer__point", ` (${Number(row.x).toFixed(2)}, ${Number(row.y).toFixed(2)})`));
      }
      if (row.error) what.append(node("span", "computer__action-error", row.error));
      const status = node(
        "span",
        "computer__action-status",
        `${OUTCOME_MARK[outcomeOf(row)] ?? "·"} ${OUTCOME_WORD[outcomeOf(row)] ?? outcomeOf(row)}`,
      );
      item.append(number, what, status);
      this.list.append(item);
    }

    const finish =
      model.finish ??
      (run.state?.computer_stop_reason
        ? { reason: run.state.computer_stop_reason, detail: "" }
        : null);
    if (finish) {
      const sentence =
        STOP_SENTENCES[finish.reason] ?? `The run stopped with reason ${finish.reason ?? "unknown"}.`;
      const suffix = finish.detail ? ` ${finish.detail}` : "";
      this.stop.textContent = `${sentence}${suffix}`;
      this.stop.hidden = false;
    } else if (run.status === "failed" && run.failed) {
      this.stop.textContent = run.failed.message || "The run failed.";
      this.stop.hidden = false;
    } else {
      this.stop.hidden = true;
    }
  }
}
