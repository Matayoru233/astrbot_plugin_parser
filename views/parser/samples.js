import { bridge, byId, makeElement, t } from "./ui.js";

export function setupSamples(run, onPlatformChange = () => {}) {
  const input = byId("source");
  const picker = byId("platform-picker");
  const rail = picker.parentElement;
  const left = byId("platforms-left");
  const right = byId("platforms-right");
  const button = byId("samples-button");
  const samplePicker = button.parentElement;
  const dropdown = byId("sample-dropdown");
  const list = byId("sample-list");
  let samplesByPlatform;
  let selectedPlatform;
  let busy = false;
  let loadAttempt = 0;

  function updateScrollButtons() {
    const overflowing = picker.scrollWidth > rail.clientWidth + 1;
    left.hidden = right.hidden = !overflowing;
    left.disabled = picker.scrollLeft <= 1;
    right.disabled = picker.scrollLeft + picker.clientWidth >= picker.scrollWidth - 1;
  }

  function toggleDropdown(open) {
    dropdown.hidden = !open;
    button.setAttribute("aria-expanded", String(open));
  }

  function renderSamples() {
    const samples = samplesByPlatform?.get(selectedPlatform) || [];
    button.disabled = busy || !selectedPlatform || samplesByPlatform === undefined
      || (samplesByPlatform !== null && !samples.length);
    if (button.disabled) toggleDropdown(false);
    if (dropdown.hidden) return;

    list.replaceChildren();
    if (samplesByPlatform === null) {
      list.append(makeElement("li", "status sample-status", t("requestFailed")));
      return;
    }

    for (const sample of samples) {
      const row = makeElement("li");
      const option = makeElement("button", "sample-option");
      option.type = "button";
      option.append(
        makeElement("span", "sample-description", sample.desc),
        makeElement("span", "sample-link", sample.text),
      );
      option.addEventListener("click", () => {
        toggleDropdown(false);
        input.focus();
        run(sample.text, selectedPlatform);
      });
      row.append(option);
      list.append(row);
    }
  }

  function localize() {
    renderSamples();
    updateScrollButtons();
  }

  for (const [control, direction] of [[left, -1], [right, 1]]) {
    control.addEventListener("click", () => {
      picker.scrollBy({ left: picker.clientWidth * direction });
    });
  }
  picker.addEventListener("scroll", updateScrollButtons, { passive: true });
  const observer = new ResizeObserver(updateScrollButtons);
  observer.observe(rail);
  observer.observe(picker);

  button.addEventListener("click", () => {
    toggleDropdown(dropdown.hidden);
    renderSamples();
  });
  button.addEventListener("keydown", (event) => {
    if (event.key !== "ArrowDown" || button.disabled) return;
    event.preventDefault();
    toggleDropdown(true);
    renderSamples();
    list.querySelector("button")?.focus();
  });
  document.addEventListener("pointerdown", (event) => {
    if (!samplePicker.contains(event.target)) toggleDropdown(false);
  });
  samplePicker.addEventListener("focusout", (event) => {
    if (!samplePicker.contains(event.relatedTarget)) toggleDropdown(false);
  });
  samplePicker.addEventListener("keydown", (event) => {
    if (event.key !== "Escape" || dropdown.hidden) return;
    toggleDropdown(false);
    button.focus();
  });

  return {
    get platform() { return selectedPlatform; },
    localize,
    setBusy(value) {
      busy = value;
      for (const tab of picker.querySelectorAll(".platform-tab")) tab.disabled = value;
      renderSamples();
    },
    async load() {
      const current = ++loadAttempt;
      const [platforms, groups] = await Promise.all([
        bridge.apiGet("platforms"),
        bridge.apiGet("samples").catch(() => null),
      ]);
      if (current !== loadAttempt) return;
      const active = platforms.find((platform) => platform.name === selectedPlatform) || platforms[0];
      if (selectedPlatform !== active?.name) {
        selectedPlatform = active?.name;
        onPlatformChange(active || null);
      }
      const tabs = document.createDocumentFragment();
      for (const platform of platforms) {
        const tab = makeElement("button", "platform-tab", platform.display_name);
        tab.type = "button";
        tab.disabled = busy;
        tab.setAttribute("aria-pressed", String(platform.name === selectedPlatform));
        tab.addEventListener("click", () => {
          if (platform.name === selectedPlatform) return;
          selectedPlatform = platform.name;
          onPlatformChange(platform);
          picker.querySelector('[aria-pressed="true"]')?.setAttribute("aria-pressed", "false");
          tab.setAttribute("aria-pressed", "true");
          tab.scrollIntoView({ block: "nearest", inline: "nearest" });
          toggleDropdown(false);
          renderSamples();
        });
        tabs.append(tab);
      }
      picker.replaceChildren(tabs);
      updateScrollButtons();
      samplesByPlatform = groups && new Map(groups.map((group) => [group.name, group.samples]));
      renderSamples();
    },
  };
}
