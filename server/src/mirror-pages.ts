import { createHash } from 'node:crypto';
import type { FastifyInstance, FastifyReply, FastifyRequest } from 'fastify';
import { signInPage, type Auth, type SignedIn } from './auth.ts';
import { object } from './contract.ts';
import type { JsonObject } from './contract.ts';
import type { BoardStore } from './database.ts';
import { answerScript, pinRaster } from './mirror-card-client.ts';
import { choiceRequiresNote } from './mirror-events.ts';
import { StoreError } from './store-error.ts';

const css = `
:root { color-scheme: light dark; font: 16px/1.5 system-ui; }
body { margin: 0; }
main { max-inline-size: 45rem; margin-inline: auto; padding: 2rem 1rem 3rem; overflow-wrap: anywhere; }
h1 { margin-block: 0 .4rem; }
h2 { margin-block: 2rem .5rem; }
nav { margin-block-end: 1.25rem; }
p { margin-block: .45rem; }
ul { padding: 0; margin: 0; list-style: none; }
li { padding: .8rem 0; border-top: 1px solid GrayText; }
label { display: block; margin-block: .5rem; }
[hidden] { display: none; }
button, input, select, textarea { font: inherit; max-inline-size: 100%; }
pre { white-space: pre-wrap; overflow-wrap: anywhere; }
.mockup { display: block; max-width: 100%; max-height: 28rem; object-fit: contain; }
.raster-pin-target { position: relative; padding: 0; }
.pin-marker { position: absolute; transform: translate(-50%, -50%); pointer-events: none;
  border: 2px solid white; color: white; background: #1b4373; border-radius: 50%; padding: 0 .45em; }
button { margin-block: .4rem; min-block-size: 2.75rem; }
fieldset { margin-block: 1rem; }
code { user-select: all; }
summary { cursor: pointer; min-block-size: 1.65rem; }
`;

const escapeMap: Record<string, string> = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
const escape = (value: string) => value.replace(/[&<>"']/g, char => escapeMap[char]);
const fmt = new Intl.DateTimeFormat('en', { dateStyle: 'medium', timeStyle: 'short', timeZone: 'UTC' });
const sourceList = new Intl.ListFormat('en');
const staleText = (days: number) => `Stale: not updated for ${days} days`;
const decisionStatus: Record<string, string> = {
  pending: 'Awaiting local delivery',
  delivered: 'Delivered to the asking agent',
  answered_locally: 'Skipped because a local answer already applies',
  withdrawn: 'Withdrawn',
  blocked: 'Delivery blocked',
  uncertain: 'Delivery uncertain',
  review_required: 'Review and resubmit this response',
};
const copyToken = `
const button = document.getElementById('copy-token');
const token = document.getElementById('machine-token');
const status = document.getElementById('copy-status');
button.addEventListener('click', async () => {
  try {
    await navigator.clipboard.writeText(token.textContent);
    status.textContent = 'Token copied.';
  } catch {
    status.textContent = 'Select the token and copy it manually.';
  }
});
button.hidden = false;
`;
const copyTokenHash = createHash('sha256').update(copyToken).digest('base64');
const pinRasterHash = createHash('sha256').update(pinRaster).digest('base64');
const answerScriptHash = createHash('sha256').update(answerScript).digest('base64');

function page(reply: FastifyReply, title: string, content: string,
  options: { tokenCopy?: boolean; images?: boolean; answer?: boolean } = {}) {
  const scripts = [options.tokenCopy && copyToken, options.images && pinRaster, options.answer && answerScript]
    .filter((script): script is string => !!script);
  const hashes = [options.tokenCopy && copyTokenHash, options.images && pinRasterHash, options.answer && answerScriptHash]
    .filter(Boolean);
  return reply.header('Referrer-Policy', 'same-origin').header('Content-Security-Policy',
    "default-src 'none'; style-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'" +
    (options.images ? "; img-src 'self'" : '') +
    (hashes.length ? '; script-src ' + hashes.map(hash => `'sha256-${hash}'`).join(' ') : ''))
    .type('text/html').send(`<!doctype html><html lang="en"><meta charset="utf-8">
      <meta name="viewport" content="width=device-width, initial-scale=1">
      <title>${escape(title)}</title><link rel="stylesheet" href="/mirrors.css">
      <main>${content}</main>${scripts.map(script => `<script>${script}</script>`).join('')}</html>`);
}

const csrfField = (csrf: string) => `<input type="hidden" name="csrf" value="${escape(csrf)}">`;
const back = '<nav><a href="/mirrors">Work Board mirrors</a></nav>';

type Form = Record<string, string | undefined>;
type Source = { project: string; source: string };
type QuestionRoute = Source & { deliverable: string; question: string };

function questionPath(scope: QuestionRoute) {
  return `/mirrors/${encodeURIComponent(scope.project)}/${encodeURIComponent(scope.source)}/questions/${encodeURIComponent(scope.deliverable)}/${encodeURIComponent(scope.question)}`;
}

function answerFields(question: JsonObject, draft: Form, linkedReview: boolean) {
  const options = Array.isArray(question.choices) ? question.choices.filter((choice): choice is string =>
    typeof choice === 'string') : [];
  const option = (value: string, label: string) =>
    `<option value="${escape(value)}"${draft.selection === value ? ' selected' : ''}>${escape(label)}</option>`;
  const choice = options.length ?
    `<label for="answer-choice">Choice</label><select id="answer-choice" name="selection"><option value="">Select a choice</option>${
      options.map((value, index) => {
        const detail = Array.isArray(question.choice_details) ? question.choice_details[index] : undefined;
        const required = choiceRequiresNote(question, index, linkedReview);
        const recommended = object(detail) && detail.recommended === true;
        return option('choice:' + value, value + (recommended ? ' (recommended)' : '') +
          (required ? ' (reason required)' : ''));
      }).join('')
    }${question.free_text_allowed === true ? option('write-in', 'Other') : ''}</select>
    <label data-decision-reason>${question.intent === 'input' ? 'Reason for this suggestion' : 'Reason for my decision'}
      <textarea name="note" maxlength="4000">${escape(draft.note ?? '')}</textarea></label>` : '';
  const custom = question.free_text_allowed === true ?
    `<label data-write-in>${options.length ? 'Other answer' : 'Your answer'}
      <textarea name="other" maxlength="4000">${escape(draft.other ?? '')}</textarea></label>` : '';
  return choice + custom;
}

export function registerMirrorPages(app: FastifyInstance, store: BoardStore, auth: Auth) {
  async function signedIn(request: FastifyRequest, reply: FastifyReply, returnTo = request.method === 'GET' ? request.url : '/mirrors') {
    const viewer = await auth.viewer(request);
    if (!viewer) await reply.code(303).redirect(signInPage(returnTo));
    return viewer;
  }

  async function form(request: FastifyRequest<{ Body: Form }>, reply: FastifyReply, returnTo?: string) {
    const viewer = await signedIn(request, reply, returnTo);
    if (!viewer) return;
    if (!auth.formMutation(request, viewer, request.body?.csrf)) {
      await reply.code(403).send({ error: 'csrf_required' });
      return;
    }
    return viewer;
  }

  app.get('/mirrors.css', async (_request, reply) => reply.type('text/css').send(css));

  app.get('/mirrors', async (request, reply) => {
    const viewer = await signedIn(request, reply);
    if (!viewer) return;
    const sources = await store.mirrors.listOrganization(viewer.org, viewer.id);
    const grants = await store.mirrorGrants.list(viewer.org, viewer.id).catch(error => {
      if (error instanceof StoreError && error.code === 'forbidden') return undefined;
      throw error;
    });
    const csrf = csrfField(viewer.csrf);
    const links = sources.map(source => {
      const url = '/mirrors/' + encodeURIComponent(source.project) + '/' + encodeURIComponent(source.source);
      const project = escape(source.project);
      const title = source.canRead ? `<a href="${url}">${project}</a>` : project;
      const remove = source.canRemove ? `<details><summary>Remove mirror</summary>
        <p>The local Work Board stays on its machine.</p>
        <form method="post" action="${url}/remove">${csrf}
          <input type="hidden" name="revision" value="${source.revision}"><button>Remove mirror</button>
        </form></details>` : '';
      return `<li>${title}<p>${source.stale ? `<strong>${staleText(source.ageDays)}.</strong> ` : ''}
        Mirrored from ${escape(source.machine)}. Last pushed ${fmt.format(new Date(source.lastPushed))} UTC.</p>${remove}</li>`;
    }).join('');
    const tokenControls = grants ? `<section><h2>Machine tokens</h2>
      ${grants.grants.length ? `<ul>${grants.grants.map(grant => `<li><strong>${escape(grant.label)}</strong>
        <p>${grant.projects.map(escape).join(', ')}</p>${grant.revoked ? '<p>Revoked</p>' :
        `<details><summary>Revoke token</summary><p>This machine loses access immediately.</p>
          ${grant.mirrors.length ? `<ul>${grant.mirrors.map(mirror =>
            `<li>${escape(mirror.project)} from ${escape(mirror.machine)} will stop updating.</li>`).join('')}</ul>` : ''}
          <form method="post" action="/mirrors/tokens/${encodeURIComponent(grant.id)}/revoke">
            ${csrf}<button>Revoke token</button></form></details>`}</li>`).join('')}</ul>` : '<p>No tokens created.</p>'}
      ${grants.projects.length ? `<h3>Create a machine token</h3><form method="post" action="/mirrors/tokens">
        ${csrf}<label>Token label <input name="label" required maxlength="100"></label>
        <fieldset><legend>Projects this token can read and push</legend>${grants.projects.map(project =>
          `<label><input type="checkbox" name="project_${escape(project)}" value="1"> ${escape(project)}</label>`).join('')}
        </fieldset><label><input type="checkbox" name="receive_answers" value="1"> Receive server answers</label>
        <button>Create token</button></form>` : ''}</section>` : '';
    return page(reply, 'Work Board mirrors', `<h1>Work Board mirrors</h1><nav><a href="/mirrors/feedback">My feedback</a></nav>
      <section><h2>Mirrored boards</h2>${links ? `<ul>${links}</ul>` : '<p>No Work Boards have been pushed.</p>'}</section>
      ${tokenControls}`);
  });

  app.post<{ Body: Form }>('/mirrors/tokens', async (request, reply) => {
    const viewer = await form(request, reply);
    if (!viewer) return;
    const projects = Object.entries(request.body).filter(([key, value]) => key.startsWith('project_') && value === '1')
      .map(([key]) => key.slice('project_'.length));
    if (!projects.length) return page(reply.code(400), 'Select projects',
      `${back}<h1>Select projects</h1><p>Choose at least one project before creating a token.</p>`);
    const created = await store.mirrorGrants.issue(viewer.org, viewer.id, request.body.label, projects, request.body.receive_answers === '1');
    return page(reply.code(201), 'Machine token created', `<h1>Machine token created</h1>
      <p>Copy this token now. This is the only time it appears.</p><p><code id="machine-token">${escape(created.token)}</code></p>
      <button type="button" id="copy-token" hidden>Copy</button><span id="copy-status" role="status"></span>
      <p>Paste it when the Work Board CLI prompts for the server token.</p>${back}`, { tokenCopy: true });
  });

  app.post<{ Params: { grant: string }; Body: Form }>('/mirrors/tokens/:grant/revoke', async (request, reply) => {
    const viewer = await form(request, reply);
    if (!viewer) return;
    await store.mirrorGrants.revoke(viewer.org, viewer.id, request.params.grant);
    store.mirrorEvents.wake();
    return reply.code(303).redirect('/mirrors');
  });

  app.get<{ Params: Source }>('/mirrors/:project/:source', async (request, reply) => {
    const viewer = await signedIn(request, reply);
    if (!viewer) return;
    const mirror = await store.mirrors.read({ org: viewer.org, ...request.params }, { person: viewer.id });
    const answerAccess = await store.mirrorEvents.status({ org: viewer.org, ...request.params }, viewer.id).catch(error => {
      if (error instanceof StoreError && error.code === 'forbidden') return undefined;
      throw error;
    });
    const { board, machine, lastPushed, conflictDetails, attachments } = mirror;
    const deliverables = Object.values(object(board.items) ? board.items : {}).filter(object);
    const goals = Object.values(object(board.goals) ? board.goals : {}).filter(object);
    const action = '/mirrors/' + encodeURIComponent(request.params.project) + '/' + encodeURIComponent(request.params.source);
    const answers = deliverables.flatMap(item => Array.isArray(item.questions)
      ? item.questions.filter(object).map(question => {
        const assets = attachments.filter(asset => asset.deliverable === item.deliverable && asset.question === question.id);
        const rasters = assets.filter(asset => !asset.bundle);
        const statuses = answerAccess?.statuses.filter(row => row.deliverable === item.deliverable && row.question === question.id);
        const last = statuses?.find(row => row.has_answer);
        const recentFeedback = statuses?.find(row => row.has_feedback);
        const cardPath = questionPath({ ...request.params, deliverable: String(item.deliverable),
          question: String(question.id) });
        const resend = [last, recentFeedback].filter((state, index, entries) => state && entries.indexOf(state) === index)
          .map(state => answerAccess?.enabled && state?.status === 'uncertain' && state.actor === viewer.id ?
          `<details><summary>Send again</summary><p>The first message may have reached the agent.</p>
            <form method="post" action="${action}/resend">${csrfField(viewer.csrf)}
              <input type="hidden" name="sequence" value="${Number(state.sequence)}"><button>Send again</button>
            </form></details>` : '').join('');
        const bundleLinks = assets.filter(asset => asset.bundle).map((asset, index) => {
          const query = new URLSearchParams({ deliverable: asset.deliverable, question: asset.question });
          const href = action + '/preview/' + encodeURIComponent(asset.hash) + '?' + query;
          return `<p><a href="${escape(href)}">View HTML mock-up ${index + 1}</a></p>`;
        }).join('');
        const images = rasters.map((asset, index) => {
          const href = action + '/assets/' + encodeURIComponent(asset.hash);
          const label = `Mock-up ${index + 1}`;
          const image = `<img class="mockup" loading="lazy" src="${href}" alt="${label}">`;
          return `<p>${image}
            <a href="${href}" target="_blank" rel="noopener">Open ${label.toLowerCase()} at full size</a></p>`;
        }).join('');
        return `<li><strong>${escape(String(question.text ?? 'Question'))}</strong>${bundleLinks}${images}
          ${last ? `<p>${escape(decisionStatus[String(last.status)] ?? String(last.status))}</p>` : ''}
          ${recentFeedback && recentFeedback !== last ? `<p>Feedback · ${escape(decisionStatus[String(recentFeedback.status)])}</p>` : ''}
          ${!question.resolution || last || recentFeedback ? `<a href="${cardPath}">Open question</a>` : ''}${resend}</li>`;
      }) : []);
    const show = (rows: typeof deliverables, heading: string) => rows.length ? `<section><h2>${heading}</h2><ul>${
      rows.map(row => `<li><strong>${escape(String(row.title ?? 'Untitled'))}</strong>${
        typeof row.status === 'string' ? ` · ${escape(row.status)}` : ''}${
        typeof row.next === 'string' && row.next ? `<p>${escape(row.next)}</p>` : ''}</li>`).join('')
    }</ul></section>` : '';
    return page(reply, request.params.project, `${back}<h1>${escape(request.params.project)}</h1>
      <p>Read-only mirror from ${escape(machine)}. Last pushed ${fmt.format(new Date(lastPushed))} UTC.</p>
      ${mirror.withheld ? '<p>Some Work Board records were withheld.</p>' : ''}
      ${mirror.stale ? `<p><strong>${staleText(mirror.ageDays)}.</strong></p>` : ''}
      ${conflictDetails.length ? `<section><h2>Conflicts</h2><ul>${conflictDetails.map(({ kind, title, sources }) =>
        `<li>${escape(kind)} &quot;${escape(title)}&quot;: ${escape(sourceList.format(sources))} differ.</li>`).join('')}</ul></section>` : ''}
      ${answers.length ? `<section><h2>Questions</h2><ul>${answers.join('')}</ul></section>` : ''}
      ${show(goals, 'Goals')}${show(deliverables, 'Deliverables')}
      ${!goals.length && !deliverables.length ? '<p>This Work Board is empty.</p>' : ''}
      <details><summary>Stored Work Board</summary><pre>${escape(JSON.stringify(board, null, 2))}</pre></details>`,
      { images: attachments.length > 0 });
  });

  app.get<{ Querystring: { before?: string } }>('/mirrors/feedback', async (request, reply) => {
    const viewer = await signedIn(request, reply);
    if (!viewer) return;
    const inbox = await store.mirrorEvents.inbox(viewer.org, viewer.id, request.query.before);
    const entries = inbox.entries.map(entry => {
      const feedback = entry.feedback;
      const pins = feedback?.pins ?? [];
      const status = entry.intent === 'input' ? 'Available to requester' :
        decisionStatus[String(entry.status)] ?? 'Delivery blocked';
      return `<li><strong>${escape(entry.question)}</strong><p>${escape(entry.project)} · ${status}</p>
        ${entry.author ? `<p>From ${escape(String(entry.author))}</p>` : ''}
        ${[entry.text, entry.note, feedback?.comment].filter(value => typeof value === 'string' && value)
          .map(value => `<p>${escape(String(value))}</p>`).join('')}
        ${pins.map(pin => `<p>Pin ${Math.round(pin.x * 100)}%, ${Math.round(pin.y * 100)}%${
          pin.kind === 'html' ? ` · ${escape(pin.screen)}` : ''}</p>`).join('')}</li>`;
    }).join('');
    const older = inbox.before ? `<p><a href="/mirrors/feedback?before=${encodeURIComponent(inbox.before)}">Older feedback</a></p>` : '';
    return page(reply, 'My feedback', `${back}<h1>My feedback</h1>${entries ? `<ul>${entries}</ul>` :
      inbox.withheld ? '' : '<p>No feedback yet.</p>'}${inbox.withheld ? '<p>Some feedback was withheld.</p>' : ''}${older}`);
  });

  const cards = '/mirrors/:project/:source/questions/:deliverable/:question';
  async function renderQuestion(reply: FastifyReply, viewer: SignedIn, params: QuestionRoute,
    draft: Form = {}, error?: string) {
    const { deliverable, question: id } = params;
    let card;
    try {
      card = await store.mirrorEvents.questionCard({ org: viewer.org, ...params }, viewer.id, deliverable, id, draft);
    } catch (failure) {
      if (!(failure instanceof StoreError) || failure.code !== 'unsafe_board') throw failure;
      return page(reply.code(409), 'Question withheld', `${back}<h1>Question withheld</h1>`);
    }
    if (!card.draftAllowed) {
      draft = {};
      error = 'unsafe_board';
    }
    const { question, consent } = card;
    const href = questionPath(params);
    const mirror = '/mirrors/' + encodeURIComponent(params.project) + '/' + encodeURIComponent(params.source);
    const hidden = csrfField(viewer.csrf) + `<input type="hidden" name="questionVersion" value="${escape(card.version)}">`;
    const action = consent ? `<form method="post" action="${href}/decision-consent">${hidden}
      <p>Source ${escape(consent.machine)} · Asking agent ${escape(String(question.asked_by))}</p>
      ${consent.approved ? '<p>Decision requested.</p><button name="action" value="withdraw">Withdraw consent</button>' :
        `<button name="action" value="approve">Send to ${escape(consent.name)}?</button>`}</form>` : '';
    const rasters = card.assets.filter(asset => asset.mime === 'image/webp');
    const images = rasters.map((asset, index) => {
      const hash = encodeURIComponent(String(asset.hash));
      const url = `${mirror}/assets/${hash}`;
      const label = `Mock-up ${index + 1}`;
      const image = `<img class="mockup" src="${url}" alt="${label}">`;
      return card.canGiveInput
        ? `<p><button type="button" class="raster-pin-target" aria-label="Pin feedback on ${label}"
          aria-describedby="raster-pin-help" data-pin-image="${hash}">${image}</button> <a href="${url}">Open full size</a></p>`
        : `<p><a href="${url}">${image} Open full size</a></p>`;
    }).join('');
    const evidence = card.assets.filter(asset => asset.mime !== 'image/webp').map((asset, index) => {
      const hash = encodeURIComponent(String(asset.hash));
      const query = new URLSearchParams({ deliverable, question: id });
      return `<p><a href="${mirror}/preview/${hash}?${escape(query.toString())}">Review HTML mock-up ${index + 1}</a></p>`;
    }).join('');
    const optionNotes = Array.isArray(card.context?.optionNotes) ? card.context.optionNotes.flatMap(row =>
      object(row) && typeof row.optionId === 'string' && typeof row.note === 'string'
        ? [`<li><strong>${escape(row.optionId)}</strong> ${escape(row.note)}</li>`] : []).join('') : '';
    const context = (typeof card.context?.summary === 'string' ? `<p>${escape(card.context.summary)}</p>` : '') +
      (optionNotes ? `<ul>${optionNotes}</ul>` : '');
    const pinFields = rasters.length ? `<p id="raster-pin-help">Use arrow keys to position a pin, then press Enter.</p>
      <output id="raster-pin-status" aria-live="polite"></output><ol id="raster-pin-list" aria-label="Image pins"></ol>
      <details><summary>Enter image pin coordinates</summary>
      <label>Mock-up <select name="asset"><option value="">No pin</option>${rasters.map((asset, index) =>
        `<option value="${escape(String(asset.hash))}"${draft.asset === asset.hash ? ' selected' : ''}>Mock-up ${index + 1}</option>`).join('')}</select></label>
      <label>Horizontal position <input type="number" name="x" min="0" max="1" step="any" value="${escape(draft.x ?? '')}"></label>
      <label>Vertical position <input type="number" name="y" min="0" max="1" step="any" value="${escape(draft.y ?? '')}"></label></details>` : '';
    const input = question.intent === 'input';
    const applied = object(question.answer) && typeof question.answer.text === 'string'
      ? `<section id="recorded-answer"><h2>Recorded answer</h2><p>${escape(question.answer.text)}</p></section>` : '';
    const outcome = card.decision ? decisionStatus[String(card.decision.status)] ?? 'Delivery blocked' : '';
    const localWin = card.decision?.status === 'answered_locally' ?
      (applied ? ' <a href="#recorded-answer">Read the recorded answer</a>' :
        ' The local answer will appear here after the next board update.') : '';
    const retry = card.decision?.status === 'uncertain' ? `<details><summary>Send Decision again</summary>
      <p>The asking agent may have received the first message.</p>
      <form method="post" action="${href}/resend">${csrfField(viewer.csrf)}
        <input type="hidden" name="sequence" value="${Number(card.decision.sequence)}"><button>Send Decision again</button>
      </form></details>` : '';
    const receipt = outcome || card.input ? `<section aria-labelledby="response-status">
      <h2 id="response-status">Response status</h2>
      ${outcome ? `<p>Decision · ${escape(outcome)}.${localWin}</p>` : ''}
      ${card.input ? '<p>Feedback · Available in the requester’s inbox.</p>' : ''}
      ${retry}
    </section>` : '';
    const unavailable = card.blocked === 'answer_waiting_outside' ? 'This question is waiting for someone else.' :
      card.blocked === 'answer_checking' ? 'The deliverable owner’s agent is checking this question.' : '';
    const changed = error === 'question_changed';
    const choices = card.canDecide || (input && card.canGiveInput)
      ? answerFields(question, changed ? { ...draft, selection: undefined } : draft, card.linkedReview) : '';
    const requester = typeof card.requesterName === 'string' ? card.requesterName : '';
    const audience = requester ? escape(requester) : 'the requester';
    const comment = card.canGiveInput ? `<label>Feedback for ${audience} only
      <textarea name="comment" maxlength="4000">${escape(draft.comment ?? '')}</textarea></label>
      <input type="hidden" name="feedback_pins" value="${escape(changed ? '' : draft.feedback_pins ?? '')}">` + pinFields : '';
    const previousDecision = changed || !choices ? [draft.selection?.replace(/^choice:/u, ''), draft.other, draft.note]
      .filter(value => !!value && value !== 'write-in') : [];
    const savedDraft = previousDecision.length || (!comment && draft.comment) ? `<section aria-labelledby="previous-draft">
      <h2 id="previous-draft">Your draft</h2>
      ${previousDecision.map(value => `<p>${escape(String(value))}</p>`).join('')}
      ${!comment && draft.comment ? `<p>${escape(draft.comment)}</p>` : ''}
    </section>` : '';
    const errors: Record<string, string> = {
      local_approval_required: 'Answer this request through its local approval workflow.',
      unsafe_board: 'Contact details were withheld. Remove them before submitting.',
      invalid_answer: 'Choose an answer or write one using Other.',
      answer_note_required: 'Add a reason for the selected choice.',
      invalid_mockup_feedback: 'Enter feedback and check that any pins are on the current mock-up.',
      answer_pending: 'A Decision is already recorded or awaiting delivery.',
      question_changed: 'The question or its evidence changed. Review it and select your answer again.',
      question_closed: 'This question has closed.',
      answered_locally: 'A local answer already applies.',
      answer_waiting_outside: 'This question is waiting for someone else.',
      answer_checking: 'The deliverable owner’s agent is checking this question.',
      forbidden: 'Your authority to submit this response has changed.',
    };
    const draftKey = 'work-board-answer:' + createHash('sha256').update(JSON.stringify([viewer.org, viewer.id, href])).digest('hex');
    const decisionReceipt = escape(String(card.decision?.sequence ?? ''));
    const inputReceipt = escape(String(card.input?.id ?? ''));
    const answer = choices || comment ? `<form id="question-answer" method="post" action="${href}/answer"
      data-draft-key="${draftKey}" data-decision-receipt="${decisionReceipt}" data-input-receipt="${inputReceipt}"
      ${error ? 'data-refused="true"' : ''}>${hidden}
      ${choices}${comment}${choices ? `<button name="send" value="response">${input ? 'Send input' : 'Submit response'}</button>` : ''}
      ${comment ? '<button name="send" value="feedback">Send feedback only</button>' : ''}</form>` : '';
    const title = String(question.headline ?? 'Work Board question');
    const asker = escape(String(question.asked_by));
    return page(reply, title, `${back}<h1>${escape(title)}</h1>
      <p>${input ? `Input goes to ${audience}.` : `The Decision and its reason go to the asking agent, ${asker}.${
        requester ? ` ${audience} can also read both in their inbox.` : ''}`}</p>
      <p>${escape(String(question.text))}</p>${images}${context || evidence ?
        `<details><summary>Go deeper</summary>${context}${evidence}</details>` : ''}
      ${unavailable ? `<p>${unavailable}</p>` : ''}${receipt}${applied}${action}
      ${error ? `<p role="alert">${errors[error] ?? 'Your response could not be submitted.'}</p>` : ''}
      ${savedDraft}${answer}`, { images: rasters.length > 0, answer: true });
  }

  app.get<{ Params: QuestionRoute }>(cards, async (request, reply) => {
    const viewer = await signedIn(request, reply);
    if (viewer) return renderQuestion(reply, viewer, request.params);
  });

  app.post<{ Params: QuestionRoute; Body: Form }>(cards + '/decision-consent', async (request, reply) => {
    const viewer = await form(request, reply, questionPath(request.params));
    if (!viewer) return;
    const { deliverable, question } = request.params;
    await store.mirrorEvents.consent({ org: viewer.org, ...request.params }, viewer.id, deliverable, question,
      request.body.questionVersion, request.body.action);
    return reply.code(303).redirect(questionPath(request.params));
  });

  app.post<{ Params: QuestionRoute; Body: Form }>(cards + '/resend', async (request, reply) => {
    const href = questionPath(request.params);
    const viewer = await form(request, reply, href);
    if (!viewer) return;
    const scope = { org: viewer.org, ...request.params };
    const { deliverable, question } = request.params;
    const current = await store.mirrorEvents.questionCard(scope, viewer.id, deliverable, question);
    const sequence = Number(request.body.sequence);
    try {
      if (!current.decision || sequence !== Number(current.decision.sequence)) throw new StoreError('answer_not_retryable');
      await store.mirrorEvents.resend(scope, viewer.id, sequence);
    } catch (error) {
      if (!(error instanceof StoreError)) throw error;
      return renderQuestion(reply.code(409), viewer, request.params, {}, error.code);
    }
    return reply.code(303).redirect(href);
  });

  async function submitAnswer(request: FastifyRequest<{ Params: Source & Partial<QuestionRoute>; Body: Form }>,
    reply: FastifyReply) {
    const deliverable = request.params.deliverable ?? request.body?.deliverable;
    const question = request.params.question ?? request.body?.question;
    const returnTo = deliverable && question ? questionPath({ ...request.params, deliverable, question }) : '/mirrors';
    const viewer = await form(request, reply, returnTo);
    if (!viewer) return;
    if (!deliverable || !question) throw new StoreError('invalid_answer');
    const body = request.body;
    const { selection, note, other, comment, asset, x, y, html_pin: htmlPin, feedback_pins: feedbackPins, questionVersion } = body;
    const params = { ...request.params, deliverable, question };
    const feedbackOnly = body.send === 'feedback';
    const chosen = selection?.startsWith('choice:') ? selection.slice('choice:'.length) : undefined;
    const writeIn = selection === 'write-in' || selection === undefined && !!other?.trim();
    const text = feedbackOnly ? undefined : writeIn ? other?.trim() : chosen ?? body.choice;
    try {
      if ((!selection && body.choice && writeIn && !feedbackOnly) ||
          (body.send === 'response' && !text)) throw new StoreError('invalid_answer');
      if ((asset && (!comment?.trim() || !x?.trim() || !y?.trim())) || (feedbackOnly && !comment?.trim())) {
        throw new StoreError('invalid_mockup_feedback');
      }
      const pins = asset ? [{ kind: 'raster', attachment_hash: asset, x: Number(x), y: Number(y) }] : [];
      if (feedbackPins) {
        try {
          const parsed = JSON.parse(feedbackPins);
          if (!Array.isArray(parsed) || parsed.length > 10 || (parsed.length && !comment?.trim())) {
            throw new StoreError('invalid_mockup_feedback');
          }
          pins.push(...parsed);
        } catch { throw new StoreError('invalid_mockup_feedback'); }
      }
      if (htmlPin) {
        if (asset || !comment?.trim()) throw new StoreError('invalid_mockup_feedback');
        try { pins.push(JSON.parse(htmlPin)); } catch { throw new StoreError('invalid_mockup_feedback'); }
      }
      const result = await store.mirrorEvents.submit({ org: viewer.org, ...params }, viewer.id, deliverable, question,
        text, feedbackOnly || writeIn ? undefined : note, writeIn,
        comment?.trim() ? { comment, pins } : undefined, questionVersion);
      const receipt = new URLSearchParams();
      if (result.sequence !== undefined) receipt.set('decision', String(result.sequence));
      if (result.inputId) receipt.set('input', result.inputId);
      return reply.code(303).redirect(returnTo + '?' + receipt);
    } catch (error) {
      if (!(error instanceof StoreError)) throw error;
      const status = error.code === 'forbidden' ? 403 : error.code === 'question_changed' ? 409 : 400;
      return renderQuestion(reply.code(status), viewer, params, body, error.code);
    }
  }

  const answerLimits = { bodyLimit: 48_000, config: { rateLimit: { max: 15, timeWindow: '1 minute' } } };
  app.post<{ Params: QuestionRoute; Body: Form }>(cards + '/answer', answerLimits, submitAnswer);
  app.post<{ Params: Source; Body: Form }>('/mirrors/:project/:source/answer', answerLimits, submitAnswer);

  app.post<{ Params: Source; Body: Form }>('/mirrors/:project/:source/resend', async (request, reply) => {
    const viewer = await form(request, reply);
    if (!viewer) return;
    const sequence = Number(request.body.sequence);
    if (!Number.isSafeInteger(sequence) || sequence < 1) throw new StoreError('invalid_cursor');
    await store.mirrorEvents.resend({ org: viewer.org, ...request.params }, viewer.id, sequence);
    return reply.code(303).redirect('/mirrors/' + encodeURIComponent(request.params.project) + '/' +
      encodeURIComponent(request.params.source));
  });

  app.post<{ Params: Source; Body: Form }>('/mirrors/:project/:source/remove', async (request, reply) => {
    const viewer = await form(request, reply);
    if (!viewer) return;
    await store.mirrors.remove({ org: viewer.org, ...request.params }, { person: viewer.id }, Number(request.body.revision));
    store.mirrorEvents.wake();
    return reply.code(303).redirect('/mirrors');
  });
}
