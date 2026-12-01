import {fetchSiteCatalog, type SiteCatalog} from '../site-rules';
import { workshopLabel, type WorkshopScope, type WorkshopClient, type WorkshopBinding } from '../../shared/workshop';
import { Platform } from '../platform';
export { Platform } from '../platform';
import { recordingLabel, type EnvironmentOption } from '../../shared/recording-environment';
import { EvidenceDB } from '../storage/database';
import { terminal } from '../../shared/contracts';
import {
  canonicalManifest,
  prepareRecording,
  uploadRecording,
} from './recording-upload';
import { displayAnswer, messageTime, PlatformError } from './agent-answer';
import { ConversationHistory } from './conversation-history';
import { ActivityView, followActivity } from './job-activity';
import { copyReply } from './reply-copy';

import {
  finishMessage,
  chooseConversation,
  loadChat,
  rememberMessage,
  type Chat,
  type MessageRef,
  type Receipt,
} from './agent-chat';

type App = { id: string; name: string; scope_ref: string; environments?: EnvironmentOption[]; workshop_scopes?: WorkshopScope[]; binding_scopes?: WorkshopScope[] };
const el = <T extends HTMLElement>(id: string) =>
  document.getElementById(id) as T;

export function explain(e: unknown) {
  if (e instanceof Error && /only one web auth flow/i.test(e.message))
    return '已有登录窗口打开。请在该窗口完成授权，或关闭窗口后重试。';
  const messages: Record<string, string> = {
    login_required: '请重新登录以继续',
    consent_required: '请登录并确认插件授权',
    user_cancelled: '已取消切换账号',
    access_denied: '当前账号没有对应的应用或数据范围权限',
    binding_conflict: '该地址已有匹配规则，或规则已在其他页面修改。请刷新后编辑已有规则。',
    not_found: '资源已不可用，请重新选择录制或解除绑定',
    upload_expired: '暂存已到期，请重新确认共享',
    manifest_conflict: '分片或源记录与已确认清单不匹配',
    quota_exceeded: '录制超过平台配额',
    scope_changed: '应用配置已更新，请重新连接并选择应用',
    account_changed: '账号已切换，请重新连接',
    message_conflict: '同一问题的提交内容已改变',
    conversation_scope_changed:'该会话属于其他绑定范围，请在当前页新建对话',
    application_unavailable: '应用暂时不可用，请稍后重试。如果持续出现，请管理员检查应用配置和 Agent Runtime 的就绪状态。',
  };
  return e instanceof PlatformError
    ? (messages[e.code] ?? '平台请求失败（' + e.status + '）')
    : e instanceof Error
      ? e.message
      : '平台连接失败';
}

export interface AgentTimeline {
  clear(): void;
  follow(job: string, platform: Platform, signal: AbortSignal, onState: (job: string, done: boolean) => void): void;
  questions(rows: {job_id: string; question: string; asked_at?: string}[], prepend: boolean): void;
}

export function setupAgentPanel(timeline?: AgentTimeline, panel?: {ticket: string; tabId: number}, onSites?: (clients: WorkshopClient[], catalog?: SiteCatalog) => void) {
  const frameTicket = panel?.ticket;
  const draftSlot = panel && 'panel-draft:' + panel.tabId;
  const input = el<HTMLInputElement>('agent-origin'),
    applications = el<HTMLSelectElement>('agent-app');
  const question = el<HTMLTextAreaElement>('agent-question'),
    send = el<HTMLButtonElement>('agent-send');
  const status = el('agent-status'),
    output = el('agent-answers'),
    older = el<HTMLButtonElement>('agent-history'),
    login = el<HTMLButtonElement>('agent-login');
  const switchAccount = el<HTMLButtonElement>('agent-switch'), accountLabel = el('agent-account');
  let connecting: Platform | undefined;
  let platform: Platform | undefined,
    selection: AbortController | undefined,
    app: App | undefined;
  let catalog: App[] = [],
    storageKey = '',
    account = '',
    history: Chat = { conversation: '', jobs: [], awaiting: [] };
  let pending: MessageRef | undefined, originalQuestion: string | undefined;
  type Turn = { job?: string; stopping: boolean };
  let turn: Turn | undefined, latestJob: string | undefined;
  let composerReady = false, posting = false;
  let draftScope = '';
  function saveDraft() {
    if (!draftSlot || !storageKey || selection?.signal.aborted) return;
    void chrome.storage.session.set({[draftSlot]: {
      ticket:frameTicket, scope:draftScope, recording:binding ?? null, text:question.value,
    }}).catch(() => { status.textContent = '草稿暂时无法保存，请保持侧栏打开。'; });
  }
  question.addEventListener('input', saveDraft);
  function clearSentDraft() {
    question.value = '';
    saveDraft();
  }
  function renderComposer() {
    const label = turn ? (turn.stopping ? '正在停止' : '停止回答') : '发送';
    send.dataset.action = turn ? 'stop' : 'send';
    send.firstElementChild!.textContent = turn ? '■' : '↑';
    send.setAttribute('aria-label', label);
    send.title = turn ? label : '发送消息（Enter）';
    send.disabled = turn ? turn.stopping : !composerReady || posting;
  }
  function resetComposer() {
    turn = undefined;
    latestJob = undefined;
    composerReady = false;
    posting = false;
    renderComposer();
  }
  function replyState(job: string, done: boolean) {
    if (job !== latestJob || (turn && turn.job !== job)) return;
    if (done) {
      latestJob = undefined;
      turn = undefined;
      if (status.textContent === '已请求停止，正在等待任务结束。') status.textContent = '已连接';
    } else {
      if (turn) return;
      turn = {job, stopping: false};
    }
    renderComposer();
  }
  async function stopReply(target: Turn, p: Platform, signal: AbortSignal) {
    if (!target.job) return; // The submit handler forwards this intent as soon as it has the receipt.
    try {
      const result = await (await p.request('/jobs/' + encodeURIComponent(target.job) + '/cancel', {
        method:'POST', signal,
      })).json();
      if (turn !== target || signal.aborted) return;
      if (result.job_id !== target.job) throw new Error('停止回执与当前问题不匹配。');
      if (!['cancel_requested', 'cancelled', 'already_terminal'].includes(result.status))
        throw new Error('尚未确认任务已停止，请重新核对。');
      if (result.status === 'cancelled') {
        replyState(target.job, true);
        status.textContent = '已连接';
      } else {
        // The stream or snapshot supplies the terminal outcome if completion won the race.
        status.textContent = '已请求停止，正在等待任务结束。';
      }
    } catch (error) {
      if (turn !== target || signal.aborted) return;
      target.stopping = false;
      status.textContent = explain(error);
      renderComposer();
    }
  }
  let streams = new AbortController();
  const recordingBox = el<HTMLFieldSetElement>('agent-recording'),
    choices = el<HTMLSelectElement>('agent-record-choice');
  const preview = el<HTMLButtonElement>('agent-record-preview'),
    share = el<HTMLButtonElement>('agent-record-share'),
    clear = el<HTMLButtonElement>('agent-record-clear');
  const sample = el('agent-record-sample'),
    recordingStatus = el('agent-record-status');
  const connection = el<HTMLDetailsElement>('agent-connection');
  const evidence = el<HTMLButtonElement>('agent-evidence-toggle');
  const drawer = el('agent-record-drawer');
  function showEvidence(open: boolean) {
    drawer.hidden = !open;
    evidence.setAttribute('aria-expanded', String(open));
  }
  evidence.onclick = () => showEvidence(Boolean(drawer.hidden));
  question.onkeydown = event => {
    if (event.key === 'Enter' && !event.shiftKey && !event.isComposing && event.keyCode !== 229) {
      event.preventDefault();
      if (!turn) send.click();
    }
  };
  connection.addEventListener('keydown', event => {
    if (event.key === 'Escape') {
      connection.open = false;
      connection.querySelector('summary')?.focus();
    }
  });
  document.addEventListener('pointerdown', event => {
    if (connection.open && !connection.contains(event.target as Node)) connection.open = false;
  });
  const jumpToEnd = el<HTMLButtonElement>('agent-scroll-end');
  let atEnd = true;
  function updateScroll() {
    if (!output.clientHeight) {
      jumpToEnd.hidden = true;
      return;
    }
    atEnd = output.scrollHeight - output.clientHeight - output.scrollTop < 48;
    jumpToEnd.hidden = atEnd;
  }
  output.addEventListener('scroll', updateScroll, {passive:true});
  jumpToEnd.onclick = () => {
    output.scrollTop = output.scrollHeight;
    updateScroll();
  };
  new ResizeObserver(updateScroll).observe(output);
  if (!timeline) {
    new MutationObserver(() => {
      if (atEnd) output.scrollTop = output.scrollHeight;
      updateScroll();
    }).observe(output, {childList:true, subtree:true});
  }
  const db = new EvidenceDB();
  let projection: Awaited<ReturnType<typeof prepareRecording>> | undefined;
  let binding: string | null | undefined;
  const historyPage = document.getElementById('conversations') ? new ConversationHistory(async (application, id) => {
    if (!platform || !catalog.some(entry => entry.id === application)) return;
    if (pending) throw new Error('请等待当前消息确认后再切换会话。');
    const p = platform;
    const key = JSON.stringify(['agent-chat', p.origin, account, application]);
    const saved = id === undefined ? undefined : await chooseConversation(key, id);
    p.signal.throwIfAborted();
    applications.value = application;
    await selectApp(saved);
  }, async before => {
    if (platform && selection) await loadPage(platform, selection.signal, before, true);
  }) : undefined;
  if (historyPage) {
    const feedback = el('conversation-feedback');
    new MutationObserver(() => {
      feedback.textContent = status.textContent === '已连接' ? '' : status.textContent;
    }).observe(status, {childList:true, subtree:true});
  }
  let before: string | null = null;
  let unavailableRecording: string | null = null;
  let projecting: AbortController | undefined;
  function resetRecording() {
    projecting?.abort();
    showEvidence(false);
    before = null;
    older.hidden = true;
    older.disabled = false;
    unavailableRecording = null;
    projection = undefined;
    binding = undefined;
    share.hidden = true;
    share.disabled = false;
    preview.disabled = false;
    clear.hidden = true;
    choices.disabled = false;
    choices.replaceChildren();
    sample.hidden = true;
    sample.textContent = '';
    recordingStatus.textContent = '';
    recordingBox.hidden = true;
  }
  function showBinding() {
    const selected =
      binding === undefined
        ? history.recordingScope === app?.scope_ref
          ? history.recording
          : null
        : binding;
    clear.hidden = !selected;
    let label = '录制';
    if (selected) label = selected === unavailableRecording ? '录制已失效' : '已关联录制';
    el('agent-evidence-label').textContent = label;
    recordingStatus.textContent = selected
      ? '当前录制 ' +
        selected +
        (selected === unavailableRecording
          ? ' 已不可查询，请解除或重新选择录制。'
          : '，可在本会话连续提问。')
      : '当前为纯文字提问';
  }
  async function listRecordings(signal: AbortSignal) {
    const list = (await db.listRecordings()).filter(
      (r) => terminal(r.state) && r.saveState === 'saved',
    ).sort((a, b) => b.startedAt.localeCompare(a.startedAt));
    signal.throwIfAborted();
    const previous = choices.value;
    choices.replaceChildren(
      new Option('选择已封存的录制', ''),
      ...list.map((r) => new Option(recordingLabel(r), r.recordingId)),
    );
    if (previous && list.some(r => r.recordingId === previous)) choices.value = previous;
    else if (previous) choices.dispatchEvent(new Event('change'));
    recordingBox.hidden = false;
    showBinding();
  }
  if (!frameTicket) window.addEventListener('hashchange', () => {
    if (!['#assistant', '#conversations'].includes(location.hash) || !app || !selection || recordingBox.hidden) return;
    const signal = selection.signal;
    void listRecordings(signal).catch(e => { if (!signal.aborted) recordingStatus.textContent = explain(e); });
  });
  choices.onchange = () => {
    projecting?.abort();
    projection = undefined;
    share.hidden = true;
    preview.disabled = false;
    sample.hidden = true;
    sample.textContent = '';
    showBinding();
  };
  clear.onclick = () => {
    if (frameTicket && binding) {
      void selectApp(undefined, null).catch(e => { status.textContent = explain(e); });
      return;
    }
    binding = null;
    showBinding();
  };
  preview.onclick = async () => {
    const p = platform,
      owner = selection,
      current = app;
    if (!p || !current || !owner || !choices.value) return;
    projecting?.abort();
    projecting = new AbortController();
    const signal = AbortSignal.any([owner.signal, projecting.signal]);
    projection = undefined;
    share.hidden = true;
    preview.disabled = true;
    try {
      const r = await db.getRecording(choices.value);
      if (!r) throw new Error('本地录制已删除');
      const result = await prepareRecording(db, r, p.origin, signal);
      signal.throwIfAborted();
      projection = result;
      const { coverage, parts } = result.manifest;
      const total = parts.reduce((v, x) => v + x.uncompressed_bytes, 0);
      recordingStatus.textContent =
        '请求 ' +
        coverage.requests.shareable +
        '/' +
        coverage.requests.saved +
        '，操作 ' +
        coverage.actions.shareable +
        '/' +
        coverage.actions.saved +
        '，排除平台流量 ' +
        (coverage.requests.platform_excluded +
          coverage.actions.platform_excluded) +
        ' 条，采集缺口 ' +
        coverage.gaps.reduce((sum, g) => sum + g.count, 0) +
        ' 项，待传 ' +
        total +
        ' 字节（压缩前）。';
      sample.textContent = result.samples.join('\n');
      sample.hidden = !result.samples.length;
      share.hidden = false;
    } catch (e) {
      if (!signal.aborted) recordingStatus.textContent = explain(e);
    } finally {
      if (!signal.aborted) preview.disabled = false;
    }
  };
  share.onclick = async () => {
    const prepared = projection,
      p = platform,
      current = app,
      owner = selection;
    if (!prepared || !p || !current || !owner || share.disabled) return;
    const signal = owner.signal,
      m = prepared.manifest;
    const key = JSON.stringify([
      'agent-upload',
      p.origin,
      account,
      current.id,
      current.scope_ref,
      m.local_recording_id,
      m.checkpoint,
      m.projection_version,
    ]);
    share.disabled = true;
    choices.disabled = true;
    preview.disabled = true;
    try {
      await navigator.locks.request(key, { signal }, async () => {
        const previous = (await chrome.storage.local.get(key))[key] as
          { attempt: string; manifest: typeof m } | undefined;
        if (
          previous &&
          canonicalManifest(previous.manifest) !== canonicalManifest(m)
        )
          throw new Error('当前投影与原清单不一致，请检查本地录制');
        const attempt = previous?.attempt ?? crypto.randomUUID();
        await chrome.storage.local.set({ [key]: { attempt, manifest: m } });
        signal.throwIfAborted();
        let rid: string;
        try {
          rid = await uploadRecording(
            prepared,
            current.id,
            current.scope_ref,
            attempt,
            p.request.bind(p),
            signal,
            (text) => {
              if (!signal.aborted) recordingStatus.textContent = text;
            },
          );
        } catch (e) {
          if (e instanceof PlatformError && e.code === 'upload_expired') {
            await chrome.storage.local.remove(key);
            throw new Error('暂存已到期，请重新确认共享以开始新上传');
          }
          throw e;
        }
        await chrome.storage.local.set({
          [key]: { attempt, manifest: m, recording_id: rid },
        });
        signal.throwIfAborted();
        if (frameTicket) {
          const draft = question.value;
          await selectApp(undefined, rid);
          if (!question.value) { question.value = draft; saveDraft(); }
          return;
        }
        binding = rid;
        share.hidden = true;
        showBinding();
      });
    } catch (e) {
      if (!signal.aborted) recordingStatus.textContent = explain(e);
    } finally {
      if (!signal.aborted) {
        share.disabled = false;
        choices.disabled = false;
        preview.disabled = false;
      }
    }
  };
  let generation = 0;
  function reset() {
    storageKey = '';
    el('agent-http-note').hidden = !/^http:\/\//i.test(input.value.trim());
    login.disabled = false;
    login.textContent = '用系统账号登录';
    switchAccount.hidden = true;
    accountLabel.hidden = true;
    resetRecording();
    historyPage?.connect(undefined, []);
    generation++;
    connecting?.controller.abort();
    connecting = undefined;
    streams.abort();
    platform?.controller.abort();
    selection?.abort();
    platform = undefined;
    account = '';
    app = undefined;
    pending = undefined;
    catalog = [];
    onSites?.([]);
    el('agent-workshop').hidden = true;
    originalQuestion = undefined;
    history = { conversation: '', jobs: [], awaiting: [] };
    applications.replaceChildren();
    if (timeline) timeline.clear(); else output.replaceChildren();
    resetComposer();
    question.value = '';
    status.textContent = '';
  }
  function follow(job: string, p: Platform, signal: AbortSignal) {
    const existing = Array.from(output.querySelectorAll('article')).find(
      (a) => a.dataset.job === job,
    );
    if (existing) return existing;
    const article = document.createElement('article'),
      state = document.createElement('small'),
      body = document.createElement('div');
    const retry = document.createElement('button');
    retry.textContent = '继续接收';
    retry.hidden = true;
    body.className = 'agent-markdown';
    article.dataset.job = job;
    const reply = document.createElement('section');
    reply.className = 'chat-reply';
    reply.setAttribute('aria-label', 'Agent 回复');
    const byline = document.createElement('div');
    byline.className = 'reply-byline';
    const duration = document.createElement('small');
    duration.className = 'reply-duration';
    byline.append('Agent', state, duration);
    const copy = document.createElement('button');
    copy.type = 'button';
    copy.className = 'reply-copy';
    copy.title = '复制回复';
    copy.setAttribute('aria-label', '复制回复');
    copy.setAttribute('aria-live', 'polite');
    copy.hidden = true;
    const activity = new ActivityView();
    reply.append(byline, activity.element, body, copy, retry);
    article.append(reply);
    output.append(article);
    const run = async () => {
      retry.hidden = true;
      const updates = followActivity(job, p.request.bind(p), signal, (data, live) => activity.update(data, live));
      try {
        const source = await displayAnswer(job, p.request.bind(p), body, state, signal, (done, timing) => {
          replyState(job, done);
          updates.observe(done);
          if (timing?.time) {
            reply.dataset.messageTime = timing.time;
            reply.title = '回答时间 ' + timing.time;
          }
          duration.textContent = timing?.duration ? '· 用时 ' + timing.duration : '';
        });
        if (!signal.aborted && source.trim()) {
          reply.dataset.complete = 'true';
          copy.onclick = () => void copyReply(copy, source);
          copy.hidden = false;
        }
      } catch (e) {
        if (signal.aborted) return;
        updates.stop();
        activity.clear();
        state.textContent = explain(e);
        if (e instanceof PlatformError && [401, 403, 404].includes(e.status))
          article.querySelector('.agent-question')?.remove();
        if (e instanceof PlatformError && [401, 403, 404].includes(e.status))
          body.replaceChildren();
        retry.hidden =
          e instanceof PlatformError && [403, 404].includes(e.status);
      }
    };
    retry.onclick = () => void run();
    void run();
    return article;
  }
  function show(chat: Chat, p: Platform, signal: AbortSignal) {
    signal.throwIfAborted();
    if (history.conversation !== chat.conversation) {
      before = null;
      older.hidden = true;
      streams.abort();
      streams = new AbortController();
      if (timeline) timeline.clear(); else output.replaceChildren();
      history.jobs = [];
    }
    latestJob = turn?.job ?? chat.jobs.at(-1);
    for (const job of chat.jobs) {
      if (history.jobs.includes(job)) continue;
      const streamSignal = AbortSignal.any([signal, streams.signal]);
      if (timeline) timeline.follow(job, p, streamSignal, replyState);
      else follow(job, p, streamSignal);
    }
    history = chat;
    historyPage?.current(app?.id ?? '', chat.conversation);
    if (!recordingBox.hidden) showBinding();
  }

  async function loadPage(p: Platform, signal: AbortSignal, cursor?: string, jump = false) {
    const conversation = history.conversation;
    if (!conversation) return;
    const page = await (
      await p.request(
        '/conversations/' +
          encodeURIComponent(conversation) +
          ((cursor || jump) ? '?limit=20' + (cursor ? '&before=' + encodeURIComponent(cursor) : '') : ''),
        { signal },
      )
    ).json();
    signal.throwIfAborted();
    if (
      history.conversation !== conversation ||
      page.conversation_id !== conversation
    )
      return;
    if (!cursor && !posting && !turn) latestJob = page.jobs.at(-1)?.job_id;
    if (timeline) {
      for (const row of page.jobs) timeline.follow(row.job_id, p, AbortSignal.any([signal, streams.signal]), replyState);
      timeline.questions(page.jobs, Boolean(cursor));
    } else {
      const fragment = document.createDocumentFragment();
      for (const row of page.jobs) {
        const article = follow(
          row.job_id,
          p,
          AbortSignal.any([signal, streams.signal]),
        );
        let label = article.querySelector<HTMLElement>('.agent-question');
        if (!label) {
          label = document.createElement('p');
          label.className = 'agent-question chat-question';
          label.setAttribute('aria-label', '你发送的消息');
          article.prepend(label);
        }
        label.textContent = row.question;
        const time = messageTime(row.asked_at);
        if (time) {
          label.dataset.messageTime = time;
          label.title = '提问时间 ' + time;
          label.tabIndex = 0;
        }
        fragment.append(article);
      }
      if (cursor) output.prepend(fragment);
      else output.append(fragment);
    }
    historyPage?.pageLoaded(page.jobs, cursor);
    historyPage?.arrange();
    if (!jump) { before = page.next_before; older.hidden = !before; }
    unavailableRecording =
      page.recording_state === 'unavailable' ? page.recording_id : null;
    if (!cursor && app) {
      history.recording = page.recording_id;
      history.recordingScope = app.scope_ref;
    }
    if (!recordingBox.hidden) showBinding();
  }
  older.onclick = async () => {
    const p = platform,
      signal = selection?.signal;
    if (!before || !p || !signal) return;
    older.disabled = true;
    try {
      await loadPage(p, signal, before);
    } catch (e) {
      if (!signal.aborted) status.textContent = explain(e);
    } finally {
      if (!signal.aborted) older.disabled = false;
    }
  };

  async function lookup(
    p: Platform,
    path: string,
    ref: MessageRef,
    signal: AbortSignal,
  ): Promise<Receipt | undefined> {
    try {
      const res = await p.request(path + '/' + encodeURIComponent(ref.key), {
        signal,
      });
      return await res.json();
    } catch (e) {
      if (
        e instanceof PlatformError &&
        e.status === 404 &&
        e.code === 'not_found'
      )
        return;
      throw e;
    }
  }

  async function selectApp(chosen?: Chat, explicitRecording?: string | null) {
    storageKey = '';
    resetRecording();
    binding = explicitRecording;
    selection?.abort();
    selection = new AbortController();
    const signal = selection.signal;
    pending = undefined;
    originalQuestion = undefined;
    streams.abort();
    streams = new AbortController();
    history = { conversation: '', jobs: [], awaiting: [] };
    if (timeline) timeline.clear(); else output.replaceChildren();
    before = null;
    older.hidden = true;
    resetComposer();
    question.value = '';
    const p = platform;
    app = catalog.find((a) => a.id === applications.value);
    historyPage?.current(app?.id ?? '', '');
    if (!p || !app) return;
    const current = app;
    const currentWorkshop=await showWorkshop(p,current,signal);
    signal.throwIfAborted();
    draftScope = JSON.stringify([chatKey(p,current,currentWorkshop),current.scope_ref]);
    if (draftSlot) {
      const draft = (await chrome.storage.session.get(draftSlot))[draftSlot] as
        {ticket:string; scope:string; recording:string | null; text:string} | undefined;
      signal.throwIfAborted();
      if (draft && draft.ticket === frameTicket && draft.scope === draftScope) {
        if (explicitRecording === undefined) binding = draft.recording ?? undefined;
        if ((binding ?? null) === draft.recording && !question.value) question.value = draft.text;
      }
    }
    const key = chatKey(p,current,currentWorkshop,binding || undefined);
    storageKey = key;
    if (explicitRecording !== undefined) saveDraft();
    await chrome.storage.local.set({
      [JSON.stringify(['agent-app', p.origin, account])]: current.id,
    });
    const saved = chosen ?? await loadChat(key);
    signal.throwIfAborted();
    show(saved, p, signal);
    const path =
      '/applications/' + encodeURIComponent(current.id) + '/messages';
    for (const ref of saved.awaiting) {
      const receipt = await lookup(p, path, ref, signal);
      signal.throwIfAborted();
      if (receipt) show(await finishMessage(key, ref, receipt), p, signal);
      else if (!pending) pending = ref;
    }
    signal.throwIfAborted();
    await loadPage(p, signal);
    await listRecordings(signal);
    // An absent receipt may still be in flight. Check again on the next click.
    if (pending)
      status.textContent =
        '上一条问题的回执尚未确认。请重新输入原问题，点击发送时会先核对回执。';
    signal.throwIfAborted();
    composerReady = true;
    renderComposer();
  }
  applications.onchange = () =>
    void selectApp().catch((e) => {
      if (!(e instanceof DOMException && e.name === 'AbortError'))
        status.textContent = explain(e);
    });
  input.oninput = reset;
  function workshopClient(p: Platform, selected: App, signal: AbortSignal): WorkshopClient {
    const path = '/applications/' + encodeURIComponent(selected.id) + '/workshop-bindings';
    const headers = {'X-Application-Scope': selected.scope_ref, 'Content-Type': 'application/json'};
    async function write(url: string, init: RequestInit) {
      try { return await p.request(url,{...init,headers,signal}); }
      catch (e) { throw new Error(explain(e)); }
    }
    return {
      destination:{origin:p.origin, account, app:selected.id, scopeRef:selected.scope_ref},
      key: JSON.stringify(['workshop-bindings', p.origin, account, selected.id]),
      name: selected.name, choices: selected.binding_scopes ?? selected.workshop_scopes ?? [],
      list: async () => (await p.request(path, {headers, signal})).json(),
      save: async (rule, scope, revision, floating, previous_id) => (await write(path, {method:'PUT',
        body:JSON.stringify({rule, environment_id:scope.environment_id, base_id:scope.base_id,
          workshop_id:scope.workshop_id, floating, previous_id, expected_revision:revision})})).json(),
      revoke: async b => { await write(path + '/' + encodeURIComponent(b.id) + '?expected_revision=' + b.revision, {method:'DELETE'}); },
    };
  }
  function chatKey(p:Platform,current:App,bound?:WorkshopBinding,explicitRecording?:string) {
    const parts=['agent-chat',p.origin,account,current.id];
    if (frameTicket) parts.push(bound?.workshop_id ?? JSON.stringify(bound ? [bound.environment_id,bound.base_id] : []));
    if (explicitRecording) parts.push('recording',explicitRecording);
    return JSON.stringify(parts);
  }
  let availableBindings: WorkshopBinding[] | undefined;
  let displayedBinding: WorkshopBinding | undefined;
  let workshopRequest = 0;
  async function showWorkshop(p: Platform, current: App, signal: AbortSignal) {
    const request = ++workshopRequest;
    const label = el('agent-workshop');
    const client = (current.binding_scopes || current.workshop_scopes) ? workshopClient(p, current, signal) : null;
    if (!frameTicket) return;
    availableBindings = undefined;
    displayedBinding = undefined;
    if (!client) {
      availableBindings = [];
      return;
    }
    label.hidden = false;
    label.textContent = '正在核对页面绑定范围';
    try {
      const bindings = await client.list();
      const result = await chrome.runtime.sendMessage({type:'float.workshop', ticket:frameTicket, bindings,destination:client.destination});
      signal.throwIfAborted();
      if (request !== workshopRequest) throw new DOMException('车间已重新核对', 'AbortError');
      if (!result?.ok) throw new Error('发送页已变化');
      availableBindings=bindings;
      displayedBinding=result.binding;
      const scope = client.choices.find(s => s.environment_id === result.binding?.environment_id && s.base_id === result.binding?.base_id && s.workshop_id === result.binding?.workshop_id);
      label.textContent = (scope ? workshopLabel(scope) : '该页面尚未绑定范围') +
        (result?.captureState === 'paused' ? ' · 页面采集已暂停，请刷新或重新打开' : '');
      return result.binding as WorkshopBinding|undefined;
    } catch (error) {
      if (signal.aborted || request !== workshopRequest) throw error;
      label.textContent='页面绑定范围暂不可用';
      throw new Error('未能核对发送页的绑定范围，请重新连接后再发送');
    }
  }
  if (frameTicket) {
    const update = async () => {
      const p = platform, current = app, signal = selection?.signal;
      if (!p || !current || !signal || signal.aborted) return;
      try {
        const next = await frameApplication();
        if (signal.aborted) return;
        if (next !== current.id) { applications.value = next; await selectApp(); return; }
        const bound = await showWorkshop(p,current,signal);
        if (!signal.aborted && storageKey !== chatKey(p,current,bound,binding || undefined)) await selectApp();
      } catch { /* The sending path rechecks the document, binding and revision. */ }
    };
    chrome.runtime.onMessage.addListener(message => { if (message.type === 'float.pageChanged' && message.tabId === panel?.tabId) void update(); });
    chrome.storage.onChanged.addListener((changes, area) => {
      if (area === 'local' && Object.keys(changes).some(key => key.startsWith('["site-rules",'))) update();
    });
  }
  let catalogRead = 0;
  async function publishRules(p: Platform, apps: App[]) {
    const read = ++catalogRead;
    const clients = apps.filter(a => a.binding_scopes || a.workshop_scopes).map(a => workshopClient(p,a,p.signal));
    const fresh = await fetchSiteCatalog(p.origin,account,clients,p.signal);
    if (read === catalogRead && p === platform) onSites?.(clients,fresh);
  }
  async function frameApplication() {
    const result = await chrome.runtime.sendMessage({type:'float.destination',ticket:frameTicket});
    if (!result?.app || !catalog.some(a => a.id === result.app)) throw new Error('当前页面的应用绑定已变化，请刷新页面');
    return result.app as string;
  }
  async function connect(interactive: boolean, switching = false) {
    if (!switching) reset();
    let started = generation;
    login.disabled = switchAccount.disabled = true;
    try {
      const url = new URL(input.value.trim());
      if (
        !['https:', 'http:'].includes(url.protocol) ||
        url.username ||
        url.password
      )
        throw new Error('请填写以 http:// 或 https:// 开头的系统网址');
      input.value = url.origin;
      const hosts = { origins: [url.protocol + '//' + url.hostname + '/*'] };
      const allowed = interactive && !frameTicket
        ? await chrome.permissions.request(hosts)
        : await chrome.permissions.contains(hosts);
      if (generation !== started) return;
      if (!allowed) throw new Error('未获得平台访问权限');
      const excluded = await chrome.runtime.sendMessage({
        type: 'agent.exclude_origin',
        ...(frameTicket ? {ticket: frameTicket} : {}),
        origin: url.origin,
      });
      if (!excluded?.ok) throw new Error('无法排除平台登录流量');
      if (generation !== started) return;
      const p = new Platform(url.origin);
      connecting = p;
      if (interactive) status.textContent = '请在登录窗口完成授权，或关闭该窗口取消登录。';
      p.signal.addEventListener(
        'abort',
        () => {
          if (generation === started && platform === p) {
            resetRecording();
            selection?.abort();
            if (timeline) timeline.clear(); else output.replaceChildren();
            applications.replaceChildren();
            resetComposer();
            question.value = '';
            historyPage?.connect(undefined, []);
            onSites?.([]);
            el('agent-workshop').hidden = true;
            status.textContent = '账号已变更，请重新登录';
          }
        },
        { once: true },
      );
      await p.login(switching ? 'select_account' : interactive, async identity => {
        p.signal.throwIfAborted();
        const nextAccount = JSON.stringify([identity.tenant_id, identity.user_id]);
        if (!interactive) {
          const saved = await chrome.storage.local.get(['agentOrigin', 'agentActiveAccount']);
          p.signal.throwIfAborted();
          if (saved.agentOrigin === p.origin && saved.agentActiveAccount && saved.agentActiveAccount !== nextAccount) {
            switchAccount.hidden = false;
            throw new PlatformError(403, 'account_changed');
          }
        }
        connecting = undefined;
        if (switching) {
          reset();
          started = generation;
          login.disabled = switchAccount.disabled = true;
        }
        platform = p;
        account = nextAccount;
        accountLabel.textContent = '当前账号　' + (identity.username?.trim() || '用户名暂不可用');
        accountLabel.hidden = switchAccount.hidden = false;
        login.textContent = '重新连接';
        await chrome.storage.local.set({agentOrigin: url.origin, agentActiveAccount: account});
      });
      const apps: App[] = await (await p.request('/applications', {})).json();
      p.signal.throwIfAborted();
      catalog = apps;
      connection.open = false;
      historyPage?.connect(p, apps);
      p.signal.throwIfAborted();
      applications.replaceChildren(
        ...catalog.map((a) => new Option(a.name, a.id)),
      );
      status.textContent = catalog.length
        ? '已连接'
        : '当前账号没有可用应用。应用须已启用浏览器插件入口，并授权给你。';
      const choice = (
        await chrome.storage.local.get(
          JSON.stringify(['agent-app', url.origin, account]),
        )
      )[JSON.stringify(['agent-app', url.origin, account])];
      p.signal.throwIfAborted();
      if (typeof choice === 'string' && catalog.some((a) => a.id === choice))
        applications.value = choice;
      await publishRules(p,apps);
      if (frameTicket) { applications.value = await frameApplication(); applications.disabled = true; }
      await selectApp();
    } catch (e) {
      if (generation === started) {
        connecting?.controller.abort();
        connecting = undefined;
        connection.open = true;
        status.textContent = switching && e instanceof Error && /closed|cancell?ed|user did not approve access/i.test(e.message)
          ? '已取消切换账号' : explain(e);
      }
    } finally {
      if (generation === started) login.disabled = switchAccount.disabled = false;
    }
  }
  login.onclick = () => void connect(true);
  switchAccount.onclick = () => void connect(true, true);
  chrome.storage.onChanged.addListener((changes, area) => {
    if (area !== 'local') return;
    const changedAccount = changes.agentActiveAccount;
    if (changedAccount && account && changedAccount.newValue !== account) {
      if (changes.agentOrigin) input.value = typeof changes.agentOrigin.newValue === 'string' ? changes.agentOrigin.newValue : '';
      if (input.value) void connect(false); else reset();
      return;
    }
    const changed = changes.agentOrigin;
    if (!frameTicket || !changed || changed.newValue === input.value) return;
    input.value = typeof changed.newValue === 'string' ? changed.newValue : '';
    if (input.value) void connect(false); else reset();
  });
  void chrome.storage.local.get('agentOrigin').then((v) => {
    if (!input.value && typeof v.agentOrigin === 'string') {
      input.value = v.agentOrigin;
      void connect(false);
    }
  });
  send.onclick = async () => {
    const p = platform,
      current = app,
      signal = selection?.signal,
      value = question.value;
    if (!p || !current || !signal || send.disabled) return;
    if (turn) {
      turn.stopping = true;
      renderComposer();
      await stopReply(turn, p, signal);
      return;
    }
    if (!value.trim()) return;
    const submitted: Turn = {stopping:false};
    turn = submitted;
    posting = true;
    renderComposer();
    const key = storageKey;
    const path =
      '/applications/' + encodeURIComponent(current.id) + '/messages';
    const ref:MessageRef = pending ?? {
      key: crypto.randomUUID(),
      conversation: history.conversation,
      scope: current.scope_ref,
      ...(binding !== undefined ? { recording: binding } : {}),
    };
    let submitting = false;
    const accepted = async (receipt: Receipt) => {
      signal.throwIfAborted();
      submitted.job = receipt.job_id;
      latestJob = receipt.job_id;
      if (submitted.stopping) void stopReply(submitted, p, signal);
      show(await finishMessage(key, ref, receipt), p, signal);
    };
    try {
      if (frameTicket) {
        if (!availableBindings) throw new Error('请等待当前页面的绑定范围核对完成');
        const resolved=await chrome.runtime.sendMessage({type:'float.workshop',ticket:frameTicket,
          destination:workshopClient(p,current,signal).destination,bindings:availableBindings});
        if (!resolved?.ok || resolved.binding?.id !== displayedBinding?.id ||
            resolved.binding?.revision !== displayedBinding?.revision || chatKey(p,current,resolved.binding,binding || undefined)!==key)
          throw new Error('发送页已变化，请核对当前绑定范围后再发送');
        if (!pending && binding == null) {
          if (resolved.page) ref.page = resolved.page;
          ref.recording = null;
        }
      }
      if (pending) {
        const receipt = await lookup(p, path, ref, signal);
        if (receipt) {
          if (!frameTicket && binding === ref.recording) binding = undefined;
          await accepted(receipt);
          if (question.value === value && value === originalQuestion) clearSentDraft();
          originalQuestion = undefined;
          pending = history.awaiting[0];
          status.textContent = '已恢复上一条问题的回答。';
          void historyPage?.refresh();
          await loadPage(p, signal);
          return;
        }
        if (ref.scope !== current.scope_ref) {
          show(await finishMessage(key, ref), p, signal);
          originalQuestion = undefined;
          pending = history.awaiting[0];
          status.textContent =
            '原应用范围已变更。请确认当前应用，再次点击发送。';
          return;
        }
        if (originalQuestion !== undefined && originalQuestion !== value) {
          status.textContent = '回执尚未确认，请恢复原问题后再发送。';
          return;
        }
      }
      pending = ref;
      originalQuestion = value;
      await rememberMessage(key, ref);
      signal.throwIfAborted();
      submitting = true;
      const result = await p.request(path, {
        method: 'POST',
        signal,
        headers: {
          'Content-Type': 'application/json',
          'X-Application-Scope': ref.scope,
        },
        body: JSON.stringify({
          question: value,
          client_message_id: ref.key,
          ...(ref.page ? {page:ref.page}:{}),
          ...(ref.conversation ? { conversation_id: ref.conversation } : {}),
          ...(ref.recording !== undefined
            ? { recording_id: ref.recording }
            : {}),
        }),
      });
      const receipt: Receipt = await result.json();
      submitting = false;
      signal.throwIfAborted();
      if (!frameTicket && binding === ref.recording) binding = undefined;
      await accepted(receipt);
      pending = history.awaiting[0];
      originalQuestion = undefined;
      if (question.value === value) clearSentDraft();
      if (!submitted.stopping) status.textContent = '已连接';
      void historyPage?.refresh();
      await loadPage(p, signal);
    } catch (e) {
      if (signal.aborted) return;
      const admissionRejected = submitting && e instanceof PlatformError &&
        e.status === 409 && e.code === 'application_unavailable';
      if (
        e instanceof PlatformError &&
        ([403, 404, 410, 422].includes(e.status) ||
          admissionRejected ||
          ['scope_changed', 'message_conflict', 'conversation_scope_changed'].includes(e.code))
      ) {
        if (e.status === 410)
          unavailableRecording = ref.recording ?? history.recording ?? null;
        show(await finishMessage(key, ref), p, signal);
        pending = history.awaiting[0];
        originalQuestion = undefined;
      }
      if (submitting && submitted.stopping && pending === ref) {
        // The POST may have succeeded. Recover its idempotent receipt without resending it.
        try {
          const receipt = await lookup(p, path, ref, signal);
          if (receipt) {
            await accepted(receipt);
            originalQuestion = undefined;
            pending = history.awaiting[0];
            if (question.value === value) clearSentDraft();
            await loadPage(p, signal);
            return;
          }
        } catch {
          if (signal.aborted) return;
        }
        status.textContent = '未能确认这条问题是否已停止。请重新连接，恢复回执后核对任务状态。';
        return;
      }
      status.textContent = admissionRejected
        ? '应用暂时无法接收问题。本次未创建任务，问题已保留，可稍后重发。如果持续出现，请管理员检查应用配置和 Agent Runtime 的就绪状态。'
        : explain(e);
    } finally {
      if (!signal.aborted) {
        if (!submitted.job && turn === submitted) turn = undefined;
        posting = false;
        renderComposer();
      }
    }
  };
  window.addEventListener(
    'pagehide',
    () => {
      selection?.abort();
      platform?.controller.abort();
    },
    { once: true },
  );
  return async function refreshEnvironments() {
    const p = platform;
    if (!p || !account || !onSites) return;
    const apps: App[] = await (await p.request('/applications', {})).json();
    p.signal.throwIfAborted();
    await publishRules(p, apps);
  };
}
