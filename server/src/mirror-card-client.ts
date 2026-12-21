export const pinRaster = `
const pinForm = document.getElementById('question-answer');
const pinField = pinForm?.elements.feedback_pins;
const targets = Array.from(document.querySelectorAll('[data-pin-image]'));
if (pinField && targets.length) {
  const list = document.getElementById('raster-pin-list');
  const status = document.getElementById('raster-pin-status');
  const clamp = value => Math.max(0, Math.min(1, value));
  let cursor = { x: 0.5, y: 0.5 };
  let move;
  const readPins = () => {
    try {
      const parsed = JSON.parse(pinField.value || '[]');
      return Array.isArray(parsed) ? parsed.filter(pin => pin && typeof pin === 'object') : [];
    } catch { return []; }
  };
  function writePins(pins) {
    pinField.value = JSON.stringify(pins);
    pinForm.dispatchEvent(new Event('input'));
  }
  function displayPins() {
    for (const target of targets) target.querySelectorAll('.pin-marker').forEach(marker => marker.remove());
    list.replaceChildren();
    for (const [index, pin] of readPins().entries()) {
      const target = targets.find(target => target.dataset.pinImage === pin.attachment_hash);
      if (!target) continue;
      const marker = document.createElement('span');
      marker.className = 'pin-marker';
      marker.style.left = 100 * pin.x + '%';
      marker.style.top = 100 * pin.y + '%';
      marker.textContent = index + 1;
      marker.setAttribute('aria-hidden', 'true');
      target.append(marker);
      const row = document.createElement('li');
      row.textContent = 'Pin ' + (index + 1) + ' ';
      for (const action of ['Move', 'Remove']) {
        const button = document.createElement('button');
        button.type = 'button';
        button.textContent = action + ' pin ' + (index + 1);
        button.onclick = () => {
          if (action === 'Remove') writePins(readPins().filter((_, position) => position !== index));
          else {
            move = index;
            cursor = { x: pin.x, y: pin.y };
            status.textContent = 'Choose a new spot for pin ' + (index + 1) + '.';
          }
          target.focus();
        };
        row.append(button);
      }
      list.append(row);
    }
  }
  for (const target of targets) {
    target.addEventListener('keydown', event => {
      if (event.key === 'Escape') { move = undefined; return; }
      const steps = { ArrowLeft:[-0.05,0], ArrowRight:[0.05,0], ArrowUp:[0,-0.05], ArrowDown:[0,0.05] };
      const step = steps[event.key];
      if (!step) return;
      event.preventDefault();
      cursor = { x: clamp(cursor.x + step[0]), y: clamp(cursor.y + step[1]) };
      status.textContent = Math.round(cursor.x * 100) + '%, ' + Math.round(cursor.y * 100) + '%. Press Enter to place.';
    });
    target.addEventListener('click', event => {
      const pins = readPins();
      if (move === undefined && pins.length >= 10) {
        status.textContent = 'Remove a pin before adding another.';
        return;
      }
      const bounds = target.querySelector('img').getBoundingClientRect();
      const x = event.detail ? clamp((event.clientX - bounds.left) / bounds.width) : cursor.x;
      const y = event.detail ? clamp((event.clientY - bounds.top) / bounds.height) : cursor.y;
      const index = move ?? pins.length;
      pins[index] = { kind: 'raster', attachment_hash: target.dataset.pinImage, x, y };
      move = undefined;
      cursor = { x: 0.5, y: 0.5 };
      writePins(pins);
      status.textContent = 'Placed pin ' + (index + 1) + '.';
    });
  }
  pinForm.addEventListener('input', event => { if (event.target === pinForm) displayPins(); });
  displayPins();
}
`;

export const answerScript = `
const form = document.querySelector('#question-answer');
if (form) {
  const key = form.dataset.draftKey;
  const version = form.elements.questionVersion.value;
  const decision = ['selection', 'note', 'other'];
  const feedback = ['comment', 'asset', 'x', 'y', 'feedback_pins'];
  const names = [...decision, ...feedback];
  try {
    const saved = JSON.parse(sessionStorage.getItem(key) || 'null');
    const versionChanged = saved && saved.version !== version;
    const sent = new URLSearchParams(location.search);
    const fields = saved?.fields || {};
    for (const [result, list] of [['decision', decision], ['input', feedback]]) {
      if (sent.get(result) && sent.get(result) === form.dataset[result + 'Receipt'] &&
          sent.get(result) !== saved?.[result + 'Receipt']) {
        for (const name of list) delete fields[name];
      }
    }
    if (versionChanged && Object.values(fields).some(Boolean) && !form.dataset.refused) {
      const notice = document.createElement('details');
      const summary = document.createElement('summary');
      summary.textContent = 'Draft from the previous question version';
      notice.append(summary);
      for (const name of ['selection', 'note', 'other', 'comment']) {
        if (!fields[name]) continue;
        const value = document.createElement('p');
        value.textContent = fields[name].replace(/^choice:/, '');
        notice.append(value);
      }
      form.before(notice);
    }
    for (const name of names) {
      const field = form.elements[name];
      if (field && !form.dataset.refused && !field.value && fields[name] &&
          (!versionChanged || ['note', 'other', 'comment'].includes(name))) field.value = fields[name];
    }
    const remember = () => {
      const fields = Object.fromEntries(names.filter(name => form.elements[name])
        .map(name => [name, form.elements[name].value]));
      // Keep the hidden Decision draft when the card no longer permits a Decision.
      if (!form.elements.selection && !form.elements.other && !versionChanged) {
        for (const name of decision) {
          if (saved?.fields?.[name]) fields[name] = saved.fields[name];
        }
      }
      sessionStorage.setItem(key, JSON.stringify({
        version, fields, decisionReceipt: form.dataset.decisionReceipt, inputReceipt: form.dataset.inputReceipt,
      }));
    };
    form.addEventListener('input', remember);
    form.addEventListener('change', remember);
    form.addEventListener('submit', remember);
    remember();
    form.dispatchEvent(new Event('input'));
  } catch {
    // The form still works when browser storage is disabled.
  }
}
const choice = form?.elements.selection;
if (choice) {
  const reason = form.querySelector('[data-decision-reason]');
  const custom = form.querySelector('[data-write-in]');
  const showChoiceFields = () => {
    if (reason) reason.hidden = !choice.value.startsWith('choice:');
    if (custom) custom.hidden = reason ? choice.value !== 'write-in' : false;
  };
  choice.addEventListener('change', showChoiceFields);
  showChoiceFields();
}
`;
