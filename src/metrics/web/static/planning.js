// Course page (WM-110): Klasse/Alter switch, alternative dates, municipality rows and availability
// marks in the team pickers. No inline handlers: everything is wired here (strict CSP).

const form = document.getElementById("course-form");

if (form) {
  // Klasse/Alter: show the inputs of the chosen kind only; at a school only Schulklasse/Lehrkräfte.
  const classAge = form.querySelector(".class-age");
  const schoolPlaces = JSON.parse(form.dataset.schoolPlaces || "{}");

  function updateKind() {
    if (!classAge) return;
    const place = form.elements.place_id?.value;
    const atSchool = Boolean(place) && schoolPlaces[place] === true;
    for (const option of classAge.querySelectorAll("[data-kind-option]")) {
      const allowed = !atSchool || option.dataset.atSchool === "1";
      option.hidden = !allowed;
      const radio = option.querySelector("input");
      if (!allowed && radio.checked) radio.checked = false;
    }
    classAge.querySelector("[data-school-hint]").hidden = !atSchool;
    const chosen = form.querySelector('input[name="class_kind"]:checked')?.value;
    for (const block of classAge.querySelectorAll("[data-kind]")) block.hidden = block.dataset.kind !== chosen;
  }
  form.addEventListener("change", (event) => {
    if (event.target.name === "class_kind" || event.target.name === "place_id") updateKind();
  });
  // The place picker is swapped by htmx after a choice or a new proposal.
  document.body.addEventListener("htmx:afterSwap", updateKind);
  updateKind();

  // Remove buttons for alternative dates and municipality rows.
  form.addEventListener("click", (event) => {
    if (event.target.matches("[data-remove]")) event.target.closest(".alt-row, tr").remove();
  });

  const addAlternative = form.querySelector("[data-add-alternative]");
  addAlternative?.addEventListener("click", () => {
    const row = document.createElement("span");
    row.className = "alt-row";
    const input = document.createElement("input");
    input.type = "date";
    input.name = "alt_date";
    input.setAttribute("aria-label", "Alternativdatum");
    // Own start and end (WM-139); left empty, the Termin's times apply.
    const [start, end] = [
      ["alt_start", "Beginn am Alternativdatum"],
      ["alt_end", "Ende am Alternativdatum"],
    ].map(([name, label]) => {
      const time = document.createElement("input");
      time.type = "time";
      time.name = name;
      time.setAttribute("aria-label", label);
      return time;
    });
    const remove = document.createElement("button");
    remove.type = "button";
    remove.className = "link-button";
    remove.dataset.remove = "";
    remove.textContent = "entfernen";
    const times = document.createElement("span");
    times.className = "alt-times";
    times.append(start, "–", end);
    row.append(input, " ", times, " ", remove);
    addAlternative.before(row);
    input.focus();
  });

  const addMunicipality = form.querySelector("[data-add-municipality]");
  addMunicipality?.addEventListener("click", () => {
    const row = document.createElement("tr");
    row.innerHTML =
      '<td><input name="origin_name" list="dl-municipality" aria-label="Gemeinde"></td>' +
      '<td><input type="number" min="0" name="origin_count" aria-label="Teilnehmende"></td>' +
      '<td><button type="button" class="link-button" data-remove>entfernen</button></td>';
    form.querySelector("[data-mun-rows]").append(row);
    row.querySelector("input").focus();
  });

  // Availability: mark everyone who is already booked at the chosen time, in both team pickers.
  const leadSelect = form.querySelector("[data-lead]");
  const support = form.querySelector("[data-support]");
  let availabilityRequest = 0;
  let busy = {};

  function updateTeam() {
    for (const option of leadSelect?.options || []) {
      if (!option.value) continue;
      const what = busy[option.value];
      option.textContent = what ? `${option.dataset.name} – belegt: ${what}` : option.dataset.name;
    }
    const lead = leadSelect?.value;
    const leadNote = form.querySelector("[data-lead-note]");
    if (leadNote) leadNote.textContent = lead && busy[lead] ? `Achtung, belegt: ${busy[lead]}` : "";

    const chosen = [];
    const clashes = [];
    for (const label of support?.querySelectorAll("[data-person]") || []) {
      const box = label.querySelector("input");
      const what = busy[label.dataset.person];
      if (box.value === lead) box.checked = false; // leading and supporting at once makes no sense
      label.classList.toggle("is-busy", Boolean(what));
      label.querySelector("[data-busy]").textContent = what ? `belegt: ${what}` : "";
      if (box.checked) {
        chosen.push(box.dataset.name);
        if (what) clashes.push(box.dataset.name);
      }
    }
    if (support) {
      support.querySelector("[data-support-summary]").textContent = chosen.join(", ") || "– niemand –";
      form.querySelector("[data-support-note]").textContent = clashes.length ? `Achtung, belegt: ${clashes.join(", ")}` : "";
    }
  }

  async function checkAvailability() {
    const date = form.elements.date?.value;
    const id = ++availabilityRequest;
    let found = {};
    if (date) {
      const params = new URLSearchParams({
        date,
        start: form.elements.start_time?.value || "",
        end: form.elements.end_time?.value || "",
        exclude: form.dataset.course || "",
      });
      const response = await fetch(`/api/planung/belegt?${params}`);
      if (id !== availabilityRequest || !response.ok) return;
      found = await response.json();
    }
    busy = found;
    updateTeam();
  }
  for (const name of ["date", "start_time", "end_time"]) form.elements[name]?.addEventListener("change", checkAvailability);
  form.addEventListener("change", (event) => {
    if (event.target.name === "lead" || event.target.name === "support") updateTeam();
  });
  document.addEventListener("click", (event) => {
    if (support?.open && !support.contains(event.target)) support.open = false; // close like a dropdown
  });
  checkAvailability();
}

// "Termine hinzufügen" (WM-111): show the fields of the chosen rhythm; add and remove date rows.
const addForm = document.querySelector("[data-add-termine]");

if (addForm) {
  function updateRhythm() {
    const rhythm = addForm.querySelector('input[name="rhythmus"]:checked')?.value;
    const dates = rhythm === "daten";
    for (const block of addForm.querySelectorAll("[data-rhythm]")) {
      const on = (block.dataset.rhythm === "dates") === dates;
      block.hidden = !on;
      for (const input of block.querySelectorAll("input")) input.disabled = !on;
    }
  }
  // "Erster neuer Termin" follows the rhythm (last date + 7 or + 14 days) until someone edits it.
  const first = addForm.querySelector('input[name="erster"]');
  const nextDates = first ? [first.dataset.nextWoechentlich, first.dataset.nextZweiwoechentlich] : [];
  addForm.addEventListener("change", (event) => {
    if (event.target.name !== "rhythmus") return;
    updateRhythm();
    const next = { woechentlich: nextDates[0], zweiwoechentlich: nextDates[1] }[event.target.value];
    if (next && nextDates.includes(first.value)) first.value = next;
  });
  addForm.addEventListener("click", (event) => {
    if (event.target.matches("[data-remove]")) event.target.closest(".alt-row").remove();
  });
  const addDate = addForm.querySelector("[data-add-date]");
  addDate?.addEventListener("click", () => {
    const row = document.createElement("span");
    row.className = "alt-row";
    const input = document.createElement("input");
    input.type = "date";
    input.name = "datum";
    input.setAttribute("aria-label", "Datum");
    const remove = document.createElement("button");
    remove.type = "button";
    remove.className = "link-button";
    remove.dataset.remove = "";
    remove.textContent = "entfernen";
    row.append(input, " ", remove);
    addDate.before(row);
    input.focus();
  });
  updateRhythm();
}

// Material (WM-140, Alex 2026-11-19): a box per item says whether the Termin needs it; the number
// next to it is greyed out while the box is not ticked. A new course ticks what the chosen format
// needs (data-format-needs) and only then sends the boxes (`material=1`); without JavaScript it takes
// the format's material when it is created.
const material = document.getElementById("material");
if (form && material) {
  const formatNeeds = JSON.parse(material.dataset.formatNeeds || "null");
  const numberOf = (box) => form.elements[`material_${box.dataset.materialItem}`];

  function markChosen() {
    if (form.elements.material) return;
    const marker = document.createElement("input");
    marker.type = "hidden";
    marker.name = "material";
    marker.value = "1";
    material.append(marker);
  }

  function follow(box) {
    const number = numberOf(box);
    number.disabled = !box.checked;
    if (box.checked && !number.value) number.value = "1";
  }

  material.addEventListener("change", (event) => {
    const box = event.target.closest("[data-material-item]");
    if (box) {
      follow(box);
      if (box.checked) numberOf(box).focus();
    }
    if (formatNeeds) markChosen();
  });

  if (formatNeeds) {
    form.addEventListener("change", (event) => {
      if (event.target.name !== "format_id") return;
      const needs = formatNeeds[event.target.value] || {};
      for (const box of material.querySelectorAll("[data-material-item]")) {
        const quantity = needs[box.dataset.materialItem];
        box.checked = Boolean(quantity);
        numberOf(box).value = quantity || "";
        follow(box);
      }
      markChosen();
    });
  }
}

// Kontakt (WM-169): the panel lists the contacts of the Ort now in the form. When the place picker
// is swapped (after a choice or a new proposal) with another Ort, the panel reloads ("kontakt-ort",
// see `_contacts.html`). Enter in the fields of a new contact adds it instead of saving the course.
if (document.getElementById("kontakt")) {
  const placeNow = () => form?.elements.place_id?.value || "";
  let place = placeNow();
  document.body.addEventListener("htmx:afterSwap", () => {
    const panel = document.getElementById("kontakt");
    if (!panel || !window.htmx || placeNow() === place) return;
    place = placeNow();
    window.htmx.trigger(panel, "kontakt-ort");
  });
  document.addEventListener("keydown", (event) => {
    if (event.key !== "Enter" || !event.target.name?.startsWith("kontakt_neu_")) return;
    event.preventDefault();
    event.target.closest("#kontakt-neu")?.querySelector("[data-contact-add]")?.click();
  });
}

// Unsaved changes (WM-168): the course form is saved with "Speichern" only (one Verlauf entry,
// hint run and calendar update per save). Every other form on the page and every link reload it, so
// show when the form holds unsaved changes, ask before another form throws them away, and let the
// browser warn before the page is left. The step options (chosen date, "Hinweise geprüft") are
// not changes of their own.
if (form && form.querySelector(".form-actions")) {
  const IGNORED = new Set(["csrf_token", "chosen", "checked", "dann"]);
  const LOST =
    "Deine Änderungen oben im Formular sind noch nicht gespeichert und gehen verloren. Trotzdem fortfahren?";
  const note = form.querySelector("[data-unsaved-note]");

  function state() {
    const entries = [];
    for (const [name, value] of new FormData(form)) {
      // A new contact's fields (WM-169) are added on their own, not with "Speichern".
      if (!IGNORED.has(name) && !name.startsWith("kontakt_neu_")) entries.push(`${name}=${typeof value === "string" ? value : value.name}`);
    }
    return entries.sort().join("&");
  }

  // A refused save shows the entered values again: they are still unsaved.
  let saved = form.hasAttribute("data-unsaved") ? null : state();
  let leaving = false;
  const dirty = () => state() !== saved;

  function update() {
    if (note) note.hidden = !dirty();
  }
  document.addEventListener("input", update);
  document.addEventListener("change", update);
  document.body.addEventListener("htmx:afterSwap", update);
  form.addEventListener("click", update); // "entfernen" buttons remove rows without an input event
  update();

  document.addEventListener(
    "submit",
    (event) => {
      if (event.target === form) {
        leaving = true;
        return;
      }
      if (dirty() && !window.confirm(LOST)) {
        event.preventDefault();
        event.stopImmediatePropagation();
        return;
      }
      leaving = true;
    },
    true,
  );

  // "Änderungen verwerfen" throws them away on purpose.
  form.querySelector("a.reset")?.addEventListener("click", () => {
    leaving = true;
  });

  window.addEventListener("beforeunload", (event) => {
    if (leaving || !dirty()) return;
    event.preventDefault();
    event.returnValue = ""; // older browsers need it set
  });
  // Back from the bfcache (or a cancelled leave): count again.
  window.addEventListener("pageshow", () => {
    leaving = false;
    update();
  });
}
