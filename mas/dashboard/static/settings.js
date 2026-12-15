/* The settings panel: the effective values, the file they come from, and the
 * few fields a person may change without editing `.env` by hand.
 *
 * The form is built from the answer `GET /settings` gives, not from a list in
 * this file: whatever groups the schema exposes appear here. A value that the
 * process environment already sets is shown but disabled, because `.env` is
 * lower precedence and pretending otherwise would be a lie.
 */

function node(tag, className, text) {
  const created = document.createElement(tag);
  if (className) created.className = className;
  if (text !== undefined) created.textContent = text;
  return created;
}

const ENV_NAMES = {
  "defaults.mode": "MAS_DEFAULTS__MODE",
  "defaults.max_sources": "MAS_DEFAULTS__MAX_SOURCES",
  "concurrency.default": "MAS_CONCURRENCY__DEFAULT",
  "concurrency.per_provider": "MAS_CONCURRENCY__PER_PROVIDER",
  "cache.enabled": "MAS_CACHE__ENABLED",
  "cache.max_age_s": "MAS_CACHE__MAX_AGE_S",
  "computer.enabled": "MAS_COMPUTER__ENABLED",
  "computer.model": "MAS_COMPUTER__MODEL",
  "computer.max_actions": "MAS_COMPUTER__MAX_ACTIONS",
  roles: "MAS_ROLES",
};

function envName(field) {
  return ENV_NAMES[field] ?? "";
}

function fromEnvironment(state, field) {
  const name = envName(field);
  if (!name) return false;
  const list = state?.environment ?? state?.data?.environment ?? [];
  return list.includes(name);
}

function field(label, control, { env = false, hint = "" } = {}) {
  const wrapper = node("label", "settings__field");
  wrapper.append(node("span", "settings__label", label));
  wrapper.append(control);
  if (env) {
    wrapper.append(node("span", "settings__env", "set by the environment — read only"));
  }
  if (hint) wrapper.append(node("span", "settings__hint", hint));
  return wrapper;
}

function numberInput(value, { min, max, step = "1" } = {}) {
  const input = node("input", "settings__input");
  input.type = "number";
  input.value = String(value);
  if (min !== undefined) input.min = String(min);
  if (max !== undefined) input.max = String(max);
  input.step = step;
  return input;
}

function textInput(value, placeholder = "") {
  const input = node("input", "settings__input");
  input.type = "text";
  input.value = value;
  input.placeholder = placeholder;
  return input;
}

function checkbox(value) {
  const input = node("input", "settings__checkbox");
  input.type = "checkbox";
  input.checked = Boolean(value);
  return input;
}

export class SettingsPanel {
  constructor({ panel, body, closeButton, api, onSaved, onClose }) {
    this.panel = panel;
    this.body = body;
    this.closeButton = closeButton;
    this.api = api;
    this.onSaved = onSaved ?? (() => {});
    this.onClose = onClose ?? (() => {});
    this.data = null;
    this.open = false;
    this.closeButton.addEventListener("click", () => this.close());
  }

  async show() {
    if (this.open) return;
    this.open = true;
    this.panel.hidden = false;
    this.body.replaceChildren(node("p", "settings__loading", "Reading settings…"));
    try {
      this.data = await this.api.settings();
      this._render(this.data);
    } catch (error) {
      this.body.replaceChildren(
        node("p", "settings__error", error.message || "The settings could not be read."),
      );
    }
  }

  close() {
    if (!this.open) return;
    this.open = false;
    this.panel.hidden = true;
    this.onClose();
  }

  _render(data) {
    this.data = data;
    const form = node("form", "settings__form");
    form.id = "settings-form";
    form.autocomplete = "off";

    const where = node("p", "settings__path");
    where.append(
      document.createTextNode("Saved in "),
      node("code", "", data.env_file),
      document.createTextNode(
        data.environment.length
          ? ` · environment overrides: ${data.environment.join(", ")}`
          : " · no environment overrides",
      ),
    );
    form.append(where);

    const gateway = node("p", "settings__gateway");
    gateway.textContent = [
      `provider ${data.provider}`,
      data.gateway?.base_url ?? "",
      data.gateway?.model ?? "",
      data.gateway?.configured ? "key configured" : "no key configured",
    ]
      .filter(Boolean)
      .join(" · ");
    form.append(gateway);

    form.append(this._defaults(data));
    form.append(this._concurrency(data));
    form.append(this._cache(data));
    form.append(this._computer(data));
    form.append(this._models(data));

    const error = node("p", "settings__error");
    error.id = "settings-error";
    error.hidden = true;
    const done = node("p", "settings__done");
    done.id = "settings-done";
    done.hidden = true;

    const save = node("button", "btn btn--primary settings__save", "Save settings");
    save.type = "submit";
    const footer = node("div", "settings__actions");
    footer.append(save, node("span", "settings__hint", "They apply to the next run."));

    form.append(footer, error, done);
    form.addEventListener("submit", (event) => {
      event.preventDefault();
      this._save(form, error, done);
    });
    this.body.replaceChildren(form);
  }

  _defaults(data) {
    const section = node("section", "settings__group");
    section.append(node("h2", "settings__heading", "Runs"));
    const mode = node("select", "settings__select");
    for (const value of ["research", "deep", "build", "computer"]) {
      const option = node("option", "", value);
      option.value = value;
      mode.append(option);
    }
    mode.value = data.defaults.mode;
    mode.id = "defaults-mode";
    mode.disabled = fromEnvironment(data, "defaults.mode");
    if (fromEnvironment(data, "defaults.mode")) mode.dataset.env = "true";
    section.append(
      field("default mode", mode, {
        env: fromEnvironment(data, "defaults.mode"),
        hint: fromEnvironment(data, "defaults.mode") ? envName("defaults.mode") : "the composer starts here",
      }),
    );
    const sources = numberInput(data.defaults.max_sources, { min: 1, max: 10 });
    sources.id = "defaults-sources";
    sources.disabled = fromEnvironment(data, "defaults.max_sources");
    if (sources.disabled) sources.dataset.env = "true";
    section.append(
      field("research source cap", sources, {
        env: sources.disabled,
        hint: sources.disabled ? envName("defaults.max_sources") : "pages one research run captures (1-10)",
      }),
    );
    return section;
  }

  _concurrency(data) {
    const section = node("section", "settings__group");
    section.append(node("h2", "settings__heading", "Concurrency"));
    const defaultInput = numberInput(data.concurrency.default, { min: 1, max: 64 });
    defaultInput.id = "concurrency-default";
    defaultInput.disabled = fromEnvironment(data, "concurrency.default");
    section.append(
      field("default", defaultInput, {
        env: defaultInput.disabled,
        hint: "model calls in flight when a provider has no explicit number",
      }),
    );
    const per = data.concurrency.per_provider ?? {};
    for (const [provider, value] of Object.entries(per)) {
      const input = numberInput(value, { min: 1, max: 64 });
      input.id = `concurrency-${provider}`;
      input.disabled = fromEnvironment(data, "concurrency.per_provider");
      section.append(
        field(provider, input, {
          env: input.disabled,
          hint: input.disabled ? envName("concurrency.per_provider") : "",
        }),
      );
    }
    return section;
  }

  _cache(data) {
    const section = node("section", "settings__group");
    section.append(node("h2", "settings__heading", "Source cache"));
    const enabled = checkbox(data.cache.enabled);
    enabled.id = "cache-enabled";
    enabled.disabled = fromEnvironment(data, "cache.enabled");
    section.append(
      field("reuse captured pages", enabled, {
        env: enabled.disabled,
        hint: enabled.disabled
          ? envName("cache.enabled")
          : "off means every fetch goes to the network",
      }),
    );
    const days = Math.round(Number(data.cache.max_age_s) / 86400);
    const age = numberInput(days, { min: 0, step: "0.5" });
    age.id = "cache-days";
    age.disabled = fromEnvironment(data, "cache.max_age_s");
    section.append(
      field("keep a capture for (days)", age, {
        env: age.disabled,
        hint: age.disabled ? envName("cache.max_age_s") : "measured from when the page was captured",
      }),
    );
    return section;
  }

  _computer(data) {
    const section = node("section", "settings__group");
    section.append(node("h2", "settings__heading", "Computer use"));
    const enabled = checkbox(data.computer.enabled);
    enabled.id = "computer-enabled";
    enabled.disabled = fromEnvironment(data, "computer.enabled");
    section.append(
      field("allow computer runs", enabled, {
        env: enabled.disabled,
        hint: enabled.disabled
          ? envName("computer.enabled")
          : "each run still needs its own permission",
      }),
    );
    const model = textInput(data.computer.model ?? "", "the provider's default");
    model.id = "computer-model";
    model.disabled = fromEnvironment(data, "computer.model");
    section.append(
      field("deciding model", model, {
        env: model.disabled,
        hint: model.disabled
          ? envName("computer.model")
          : "the model that plans each desktop step",
      }),
    );
    const actions = numberInput(data.computer.max_actions, { min: 1, max: 50 });
    actions.id = "computer-actions";
    actions.disabled = fromEnvironment(data, "computer.max_actions");
    section.append(
      field("actions per run", actions, {
        env: actions.disabled,
        hint: actions.disabled ? envName("computer.max_actions") : "1-50",
      }),
    );
    section.append(node("p", "settings__hint", `backend ${data.computer.backend}`));
    return section;
  }

  _models(data) {
    const section = node("section", "settings__group");
    section.append(node("h2", "settings__heading", "Models by role"));
    const disabled = fromEnvironment(data, "roles");
    const roles = data.roles ?? {};
    if (!Object.keys(roles).length) {
      section.append(node("p", "settings__hint", "This settings schema names no roles."));
      return section;
    }
    for (const role of Object.keys(roles).sort()) {
      const group = node("fieldset", "settings__role");
      group.append(node("legend", "settings__role-name", role));
      const links = roles[role] ?? [];
      links.forEach((link, index) => {
        const input = textInput(link.model ?? "", "provider default");
        input.id = `role-${role}-${index}`;
        input.dataset.role = role;
        input.dataset.index = String(index);
        input.dataset.provider = link.provider;
        input.disabled = disabled;
        group.append(
          field(link.provider, input, {
            env: disabled,
            hint: disabled ? envName("roles") : index === 0 ? "first link" : "fallback",
          }),
        );
      });
      section.append(group);
    }
    if (disabled) {
      section.append(
        node("p", "settings__hint", "MAS_ROLES is set in the environment; unset it to edit roles."),
      );
    }
    return section;
  }

  _payload(form) {
    const data = this.data;
    const payload = {};
    const defaults = {};
    if (!fromEnvironment(data, "defaults.mode")) {
      defaults.mode = form.querySelector("#defaults-mode").value;
    }
    if (!fromEnvironment(data, "defaults.max_sources")) {
      defaults.max_sources = Number(form.querySelector("#defaults-sources").value);
    }
    if (Object.keys(defaults).length) payload.defaults = defaults;

    const concurrency = {};
    if (!fromEnvironment(data, "concurrency.default")) {
      concurrency.default = Number(form.querySelector("#concurrency-default").value);
    }
    if (!fromEnvironment(data, "concurrency.per_provider")) {
      const per = {};
      for (const provider of Object.keys(data.concurrency.per_provider ?? {})) {
        const input = form.querySelector(`#concurrency-${provider}`);
        if (input) per[provider] = Number(input.value);
      }
      if (Object.keys(per).length) concurrency.per_provider = per;
    }
    if (Object.keys(concurrency).length) payload.concurrency = concurrency;

    const cache = {};
    if (!fromEnvironment(data, "cache.enabled")) {
      cache.enabled = form.querySelector("#cache-enabled").checked;
    }
    if (!fromEnvironment(data, "cache.max_age_s")) {
      cache.max_age_s = Number(form.querySelector("#cache-days").value) * 86400;
    }
    if (Object.keys(cache).length) payload.cache = cache;

    const computer = {};
    if (!fromEnvironment(data, "computer.enabled")) {
      computer.enabled = form.querySelector("#computer-enabled").checked;
    }
    if (!fromEnvironment(data, "computer.max_actions")) {
      computer.max_actions = Number(form.querySelector("#computer-actions").value);
    }
    if (!fromEnvironment(data, "computer.model")) {
      const model = form.querySelector("#computer-model").value.trim();
      if (model) computer.model = model;
    }
    if (Object.keys(computer).length) payload.computer = computer;

    if (!fromEnvironment(data, "roles")) {
      const roles = {};
      for (const input of form.querySelectorAll("input[data-role]")) {
        const role = input.dataset.role;
        roles[role] ??= [];
        roles[role].push({
          provider: input.dataset.provider,
          model: input.value.trim(),
        });
      }
      if (Object.keys(roles).length) payload.roles = roles;
    }
    return payload;
  }

  async _save(form, error, done) {
    error.hidden = true;
    done.hidden = true;
    const save = form.querySelector(".settings__save");
    save.disabled = true;
    save.textContent = "Saving…";
    try {
      const payload = this._payload(form);
      const response = await this.api.saveSettings(payload);
      this.data = response.settings;
      this._render(response.settings);
      this.onSaved(response.settings);
    } catch (failure) {
      error.hidden = false;
      error.textContent = failure.message || "The settings were not accepted.";
      save.disabled = false;
      save.textContent = "Save settings";
      return;
    }
    const fresh = this.body.querySelector("#settings-done");
    if (fresh) {
      fresh.hidden = false;
      fresh.textContent = "Saved. These values apply to the next run.";
    }
  }
}
