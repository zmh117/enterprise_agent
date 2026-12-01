import {localPageRule} from '../site-rules';
import { originOf, supportedUrl } from '../../shared/policy';
import { platformTraffic } from '../../shared/platform-traffic';
import { observeWorkerTask } from './worker-task';

type DocumentGrant = {nonce: string; top: string};

export function hostPattern(origin: string) {
  const url = new URL(origin);
  return url.protocol + '//' + url.hostname + '/*';
}

async function permitted(url: string) {
  const origin = originOf(url);
  return !!origin && supportedUrl(url) && !platformTraffic(url) &&
    (await localPageRule(url))?.floating === true &&
    await chrome.permissions.contains({origins: [hostPattern(origin)]});
}
async function attach(tabId: number, url: string, documentId?: string) {
  if (!await permitted(url)) {
    await disablePanel(tabId);
    return;
  }
  try {
    await chrome.scripting.executeScript({
      target: documentId ? {tabId, documentIds: [documentId]} : {tabId, frameIds: [0]},
      files: ['float-host.js'],
    });
  } catch { /* A closed or navigated tab is no longer a target. */ }
}
async function disablePanel(tabId: number) {
  // Re-read the current document inside the lock: a newer navigation may already be allowed.
  await navigator.locks.request('assistant-site:' + tabId, async () => {
    const key = 'float-ticket:' + tabId;
    if (!(await chrome.storage.session.get(key))[key]) return;
    const top = await chrome.webNavigation.getFrame({tabId, frameId: 0});
    if (top && await permitted(top.url)) return;
    await chrome.storage.session.remove([key, 'panel-draft:' + tabId]);
    await chrome.sidePanel.setOptions({tabId, enabled: false});
    await chrome.tabs.sendMessage(tabId, {type:'float.remove'}, {frameId:0}).catch(() => {});
  });
}
async function refreshTabs() {
  for (const tab of await chrome.tabs.query({})) {
    if (!tab.id || !tab.url || tab.incognito) continue;
    if (await permitted(tab.url)) await attach(tab.id, tab.url);
    else await disablePanel(tab.id);
  }
}
export function listenForFloatSites() {
  chrome.webNavigation.onCommitted.addListener(e => {
    if (e.frameId === 0) void observeWorkerTask('核对侧栏页面', disablePanel(e.tabId));
  });
  chrome.webNavigation.onDOMContentLoaded.addListener(e => {
    if (e.frameId === 0) void observeWorkerTask('加载浮窗', attach(e.tabId, e.url, e.documentId));
  });
  async function routeChanged(event: {tabId: number; frameId: number; url: string; documentId: string}) {
    if (event.frameId !== 0) return;
    if (await permitted(event.url)) {
      await attach(event.tabId, event.url, event.documentId);
      await Promise.all([
        chrome.tabs.sendMessage(event.tabId, {type:'float.pageChanged'}, {frameId:0}).catch(() => {}),
        chrome.runtime.sendMessage({type:'float.pageChanged', tabId:event.tabId}).catch(() => {}),
      ]);
    } else await disablePanel(event.tabId);
  }
  const refresh = () => { void observeWorkerTask('刷新站点浮窗', refreshTabs()); };
  chrome.storage.onChanged.addListener((changes, area) => {
    if (area === 'local' && (changes.agentOrigin || changes.agentActiveAccount ||
      Object.keys(changes).some(key => key.startsWith('["site-rules",')))) refresh();
  });
  const refreshRoute = (event: Parameters<typeof routeChanged>[0]) => { void observeWorkerTask('更新页面浮窗', routeChanged(event)); };
  chrome.webNavigation.onHistoryStateUpdated.addListener(refreshRoute);
  chrome.webNavigation.onReferenceFragmentUpdated.addListener(refreshRoute);
  chrome.runtime.onStartup.addListener(refresh);
  chrome.runtime.onInstalled.addListener(refresh);
  chrome.permissions.onRemoved.addListener(refresh);
}

// Capture commands are only accepted from the authorized top document.
export async function floatHostPage(sender: chrome.runtime.MessageSender, ticket: unknown) {
  const tabId = sender.tab?.id;
  if (tabId === undefined || sender.tab?.incognito || sender.frameId !== 0 ||
      !sender.documentId || typeof ticket !== 'string') return;
  const key = 'float-ticket:' + tabId;
  const grant = (await chrome.storage.session.get(key))[key] as DocumentGrant | undefined;
  if (grant?.nonce !== ticket || grant.top !== sender.documentId) return;
  const top = await chrome.webNavigation.getFrame({tabId, frameId:0});
  if (top?.documentId === sender.documentId && await permitted(top.url)) return top;
}

export async function preparePanel(sender: chrome.runtime.MessageSender) {
  const tabId = sender.tab?.id;
  if (tabId === undefined || sender.tab?.incognito || sender.frameId !== 0 || !sender.documentId) return;
  return navigator.locks.request('assistant-site:' + tabId, async () => {
    const top = await chrome.webNavigation.getFrame({tabId, frameId:0});
    if (!top || top.documentId !== sender.documentId || !await permitted(top.url)) return;
    const key = 'float-ticket:' + tabId;
    const previous = (await chrome.storage.session.get(key))[key] as DocumentGrant | undefined;
    const nonce = previous?.top === top.documentId ? previous.nonce : crypto.randomUUID();
    await chrome.storage.session.set({[key]: {nonce, top: top.documentId}});
    await chrome.sidePanel.setOptions({tabId, enabled:true, path:panelPath(tabId, nonce)});
    return nonce;
  });
}

function panelPath(tabId: number, ticket: string) {
  return 'side-panel.html?tab=' + tabId + '&ticket=' + encodeURIComponent(ticket);
}

// A tab opening the same extension URL is not a Chrome side panel. Do not infer
// the business page from the active tab or from a tab id supplied by a message.
export async function panelPage(sender: chrome.runtime.MessageSender, ticket: unknown) {
  if (sender.tab || !sender.url || typeof ticket !== 'string' || !ticket) return;
  const tabId = Number(new URL(sender.url).searchParams.get('tab'));
  if (!Number.isSafeInteger(tabId) || tabId <= 0 ||
      sender.url !== chrome.runtime.getURL(panelPath(tabId, ticket))) return;
  // Chrome can omit both tab and documentId from native side-panel messages.
  const contexts = await chrome.runtime.getContexts({contextTypes:['SIDE_PANEL'], documentUrls:[sender.url],
    ...(sender.documentId ? {documentIds:[sender.documentId]} : {})});
  if (!contexts.length) return;
  const key = 'float-ticket:' + tabId;
  const grant = (await chrome.storage.session.get(key))[key] as DocumentGrant | undefined;
  if (grant?.nonce !== ticket) return;
  const top = await chrome.webNavigation.getFrame({tabId, frameId:0});
  if (top && top.documentId === grant.top && await permitted(top.url)) return {tabId, top};
}
