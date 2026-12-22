"""Opt-in Chrome CDP doorbell for an already-authenticated, exact ChatGPT chat.

Adapted as an independent AI Commerce component after reading the user's
AIOS-Renew local_chat_wake.py source. Fresh direct Project tabs have a
click-based cleanup deadline independent of delivery evidence.

A witnessed browser user turn is only *UI evidence*, not an authenticated
ChatGPT server receipt or proof of autonomous Brain continuation. D2 therefore
continues to return UNKNOWN and holds the event against blind replay.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from weakref import WeakValueDictionary
import hashlib
import json
import os
import re
import secrets
import time
from contextlib import contextmanager, nullcontext, suppress
from urllib.parse import urlsplit
from typing import Callable, Protocol
from pathlib import Path

from ..creative.brain_aggregate import MAX_RESPONSE_BYTES as _A03_BRAIN_DOT_MAX_BYTES
from ..wakehub_cdp import authenticated_turn as cdp_turn
from .conversation_binding import ResolvedBinding, _CHAT, _REPOSITORY, _endpoint
from .trusted_origin import (
    CompleteSearchDomainWitness, OriginError, PrivateOriginSnapshot,
    LocalCallerAttestation, OriginAuthority,
    RendezvousEmission, RendezvousHit, RendezvousObservation,
    VerifiedNativeOriginEvidenceConsumer, _MARKER, _private_id, _valid_origin,
)
from .wake_adapter import WakeReceipt
from ._private_state import PrivateJsonState, PrivateStateError

_EVENT = re.compile(r"ef02-completion-v1:[0-9a-f]{64}\Z")
_LOCAL_UI_EVENT = re.compile(r"(?:ef02-completion|github-issue-created)-v1:[0-9a-f]{64}\Z")
_UI_TURN_REF = re.compile(r"[0-9a-zA-Z._-]{1,64}\Z")
_DOCUMENT_CLOCK = "() => performance.timeOrigin"
_OWNER_PROJECT_ID = "g-p-6ae033d2225881919f3ef290406403b1"
_DOT_URL = re.compile(r"https://chatgpt\.com/dots/[0-9a-f]{64}~[0-9a-f]{32}\Z")
_OWNER_DOT_URL_SHA256 = "e71dadc1a4ec2ebae7d7e58a77dfb1a13cb9e76b17f34636463af8dcd249febe"
_PROJECT_NAVIGATION_MS = 60_000
_PROJECT_SETTLE_SECONDS = 5
_PROJECT_READY_SECONDS = 60
_PROJECT_SEND_READY_MS = 20_000
# Reuse the former native settle allowance inside the readiness poll.
_PROJECT_NATIVE_READY_GRACE_MS = 1_500
_PROJECT_SEND_READINESS_FAILURES = frozenset({
    "DRAFT_PRESENT", "SURFACE_UNPROVEN", "SEND_BUTTON_ABSENT", "SEND_BUTTON_DISABLED",
    "SEND_BUTTON_AMBIGUOUS", "SEND_BUTTON_UNPROVEN", "TARGET_PAGE_CHANGED",
    "PROJECT_SEND_READY_TIMEOUT", "PROJECT_CDP_UNAVAILABLE",
})
_DOT_INSERT_PRECHECK_PHASES = ("INITIAL", "AFTER_FOCUS", "AFTER_REFOCUS", "BEFORE_WRITE")
_DOT_INSERT_PRECHECK_REASONS = (
    "DOCUMENT",
    "NOT_READY",
    "ROUTE",
    "AUTHORITY",
    "ACCOUNT",
    "AUTH",
    "OVERLAY",
    "GENERATION",
    "BUSY",
    "THREAD",
    "INVENTORY_INVALID",
    "INVENTORY_AMBIGUOUS",
    "INVENTORY_HISTORY_LIST",
    "INVENTORY_LIMIT",
    "INVENTORY_ROW_SCOPE",
    "INVENTORY_ROW_ID",
    "INVENTORY_BODY",
    "INVENTORY_AUTHOR",
    "INVENTORY_TEXT_SCOPE",
    "INVENTORY_STRAY_ID",
    "INVENTORY_CHANGED",
    "COMPOSER",
    "EDITOR_COUNT",
    "EDITOR_BLOCKED",
    "SEND_CONTROL",
    "DUPLICATE",
)
_DOT_INSERT_PRECHECK_CODES = {
    f"DOT_INSERT_{phase}_{reason}": f"T06_INSERT_{phase}_{reason}"
    for phase in _DOT_INSERT_PRECHECK_PHASES for reason in _DOT_INSERT_PRECHECK_REASONS
}
_DOT_INSERT_FAILURE_STEPS = {
    **_DOT_INSERT_PRECHECK_CODES,
    "DOT_INSERT_PRECHECK_BLOCKED": "T06_INSERT_PRECHECK_BLOCKED",
    "DOT_INSERT_UNEXPECTED_DRAFT": "T06_INSERT_UNEXPECTED_DRAFT",
    "DOT_INSERT_FOCUS_IDENTITY_BLOCKED": "T06_INSERT_FOCUS_IDENTITY_BLOCKED",
    "DOT_INSERT_SELECTION_BLOCKED": "T06_INSERT_SELECTION_BLOCKED",
    "DOT_INSERT_COMMAND_REJECTED": "T06_INSERT_COMMAND_REJECTED",
    "DOT_INSERT_COMMAND_UNKNOWN": "T06_INSERT_COMMAND_UNKNOWN",
    "DOT_INSERT_READBACK_UNPROVEN": "T06_INSERT_READBACK_UNPROVEN",
}
_DOT_INSERT_FAILURE_CODES = frozenset(_DOT_INSERT_FAILURE_STEPS)
_DOT_INSERT_INITIAL_HISTORY_RECHECK = frozenset(
    f"DOT_INSERT_INITIAL_INVENTORY_{reason}"
    for reason in ("HISTORY_LIST", "ROW_SCOPE", "BODY", "STRAY_ID", "AMBIGUOUS")
)
_DOT_PREFLIGHT_INVENTORY_INVALID = "DOT_INVENTORY_PREFLIGHT_INVALID"
_DOT_PREFLIGHT_INVENTORY_UNSTABLE = "DOT_INVENTORY_PREFLIGHT_UNSTABLE"
_DOT_RECHECK_INVENTORY_HOLDS = frozenset({
    "DOT_INVENTORY_RECHECK_INVALID",
    "DOT_INVENTORY_RECHECK_GREW",
    "DOT_INVENTORY_RECHECK_SHRANK",
    "DOT_INVENTORY_RECHECK_REPLACED",
})
_PROJECT_NATIVE_CLICK_MS = 10_000
_PROJECT_USER_OBSERVE_SECONDS = 45
_PROJECT_POLL_SECONDS = 0.1
_LOCAL_UI_REF_PREFIX = "localui-"
_LOCAL_UI_TURN_REF = re.compile(r"localui-[0-9a-f]{56}\Z")
_EXACT_BUBBLE_WITHOUT_REF = "EXACT PROJECT BUBBLE WITHOUT REF"
LOCAL_UI_OWNER_AUTHORIZED_TURN_OBSERVED = "LOCAL_UI_OWNER_AUTHORIZED_TURN_OBSERVED"
LOCAL_UI_EXISTING_TURN_RECONCILED = "LOCAL_UI_EXISTING_TURN_RECONCILED"
_COMPOSER = ('#prompt-textarea[contenteditable="true"], '
             'main form [contenteditable="true"][role="textbox"][aria-multiline="true"]')
# The observed Vietnamese ChatGPT send button has an aria-label beginning
# with "Gửi" and a child SVG.icon-primary-action, but no English "Send" label.
# Match BOTH attributes to avoid accepting unrelated localized actions. The
# page guard additionally scopes candidates to one exact-chat composer form,
# requires a single visible, enabled button and checks exact staged text.
_SEND = ('[data-testid="send-button"], '
         'button[type="submit"][aria-label="Send"], '
         'button[aria-label^="Gửi"]:has(svg.icon-primary-action)')
_STOP = '[data-testid="stop-button"]'
_LOGIN = '[data-testid="login-button"], a[href^="/auth/login"]'
_WORK = '[data-workspace-type="team"], [data-workspace-type="enterprise"], [data-workspace-type="business"], [data-testid="work-composer"]'

# All page-side scripts return bounded status codes, never transcript contents,
# cookies, account data or ChatGPT response text.
_PROJECT_LINK_NORMALIZATION = """
const normalizeProjectLocation = (url, activation) =>
  activation && url !== 'https://chatgpt.com/' ? url.replace(/\\/$/, '') : url;
const exactLinkHref = node => {
  const raw = node.getAttribute('href');
  if (!raw) return '';
  const expected = raw.startsWith('/') && !raw.startsWith('//') ? 'https://chatgpt.com' + raw : raw;
  return node.href === expected ? expected : '';
};
"""
def _dot_guard_script() -> str:
    return """
const DOT_THREAD_SEL = 'main[data-codex-composer-reference-drop-target]';
const DOT_WRAP_SEL = '.composer-wrap';
const DOT_ROOT_SEL = '[data-dot-composer]';
// These layout selectors are used only to detect drafts before closing an owned tab.
const DOT_FOOTER_SEL = '[data-composer-footer-responsive][data-composer-rows]';
const DOT_MARKDOWN_SEL = '[data-composer-markdown]';
const DOT_EDITOR_SEL = 'div[contenteditable="true"][role="textbox"][aria-multiline="true"]';
const DOT_EXTRA_STOP_SEL = '[data-testid="stop-generating-button"], [data-testid="stop-streaming-button"], ' +
  'button[aria-label="Stop generating" i], button[aria-label="Stop streaming" i], ' +
  'button[aria-label="D\\u1eebng t\\u1ea1o"], button[aria-label="D\\u1eebng t\\u1ea1o ph\\u1ea3n h\\u1ed3i"]';
const DOT_AUTHOR_ATTRS = [
  'data-message-author-role', 'data-turn', 'data-author-role', 'data-author', 'data-sender-role',
];
const DOT_AUTHOR_SCOPE_SEL = '[data-dot-message], [data-user-message-bubble], ' +
  '[data-message-author-role], [data-turn], [data-author-role], [data-author], [data-sender-role], [data-role]';
const DOT_OWNER_LIKE_ROLES = new Set(['user', 'owner', 'human', 'self', 'me', 'member', 'author']);
const DOT_OTHER_NON_USER_ROLES = new Set(['system', 'tool']);
const DOT_DECORATION_CONTROL_SEL = 'button.reply-reference.reply-chain-reference, .attachment-image-card';
const DOT_FULL_ID = /^[0-9a-f]{32}~[0-9a-f]{32}~CalpicoMessage~(Sentinel_[0-9a-f]{32})$/;
const DOT_PROJ_REF = /^Sentinel_[0-9a-f]{32}$/;
const DOT_MAX_TURN_NODES = 4096;
const DOT_MAX_ROWS = 2048;
const sendSel = args.send;
const nativeProjectDraft = !args.project && args.dotTarget === true && args.nativeProjectSend === true;
const visible = sel => [...document.querySelectorAll(sel)].filter(e => {
  if (!e.getClientRects().length) return false;
  const s = getComputedStyle(e);
  return !!s && s.visibility === 'visible' && s.display !== 'none';
});
const opaqueEnough = el => {
  for (let node = el; node; node = node.parentElement) {
    const s = getComputedStyle(node);
    if (!s || s.opacity === '0') return false;
  }
  return true;
};
const renderedEl = el => {
  if (!el || el.nodeType !== 1) return false;
  if (el.matches('[hidden], [inert], [aria-hidden="true"]') ||
      el.closest('[hidden], [inert], [aria-hidden="true"]')) return false;
  const style = getComputedStyle(el);
  return !!style && style.visibility === 'visible' && style.display !== 'none' &&
    style.opacity !== '0' && style.contentVisibility !== 'hidden';
};
const visibleRendered = el => {
  if (!renderedEl(el) || !el.getClientRects().length) return false;
  for (let p = el.parentElement; p; p = p.parentElement) {
    if (!renderedEl(p)) return false;
  }
  return true;
};
const sameDocument = () => !args.documentClock || performance.timeOrigin === args.documentClock;
const sameRoute = () => typeof args.url === 'string' && location.href === args.url;
const projectMatches = () => args.project === false && args.dotTarget === true &&
  args.nativeProjectSend === true &&
  typeof args.documentClock === 'number' && Number.isFinite(args.documentClock) && args.documentClock > 0;
const accountMatches = () => {
  const accounts = [...document.querySelectorAll('[data-account-id]')];
  if (args.a03OwnerRoomMode === true) return !args.account_id && accounts.length === 0;
  if (!args.account_id) {
    if (!accounts.length) return true;
    const vals = accounts.map(a => a.getAttribute('data-account-id'));
    return vals.every(v => typeof v === 'string' && v.length > 0 && v === vals[0]);
  }
  return accounts.length === 1 && accounts[0].getAttribute('data-account-id') === args.account_id;
};
const verificationSelector = 'input[autocomplete="one-time-code"], input[type="password"], form[action^="/auth/"]';
const authBlocked = () => visible(args.login).length || visible(args.work).length ||
  visible(verificationSelector).length;
const dotThread = () => {
  const threads = [...document.querySelectorAll(DOT_THREAD_SEL)];
  return threads.length === 1 && visibleRendered(threads[0]) ? threads[0] : null;
};
const dotHistoryList = thread => {
  if (!thread) return null;
  const lists = [...document.querySelectorAll('.message-list')];
  return lists.length === 1 && thread.contains(lists[0]) && visibleRendered(lists[0])
    ? lists[0] : null;
};
const DOT_DRAFT_EDITOR_SEL = 'textarea, [contenteditable]:not([contenteditable="false"]), [role="textbox"]';
const dotDraftText = el =>
  (typeof el.value === 'string' && el.value !== '') ? el.value : (el.textContent || '');
const DOT_DRAFT_CHIP_SEL =
  '[data-testid*="attachment-chip" i], [data-testid*="file-preview" i], [data-testid*="file-chip" i]';
const DOT_DRAFT_MEDIA_SEL = 'img, video, audio, object, embed, canvas';
const dotComposerRegion = (thread, list, root) => {
  if (!thread || !list || !root || root === thread || !thread.contains(root) ||
      list.contains(root) || root.contains(list)) return null;
  let region = root;
  while (region.parentElement && region.parentElement !== thread &&
         !region.parentElement.contains(list)) region = region.parentElement;
  return region;
};
const dotComposerMedia = (region, list) =>
  [...region.querySelectorAll(DOT_DRAFT_MEDIA_SEL),
   ...[...(region.parentElement?.children || [])].filter(el =>
     !list.contains(el) && !el.contains(list) && el.matches(DOT_DRAFT_MEDIA_SEL))]
    .some(visibleRendered);
const dotDraftAttachment = (el, list) => !list?.contains(el) &&
  (el.matches('input[type="file"]') ? !!el.files?.length : visibleRendered(el));
const dotSurfaceFailure = (readbackOnly = false) => {
  if (authBlocked()) return 'AUTH';
  const thread = dotThread();
  if (!thread) return 'THREAD';
  // Loading history is not a busy composer; validate the visible rows separately.
  if (!readbackOnly && thread.closest('[aria-busy="true"]')) return 'BUSY';
  if (visible(
      'dialog[open], [role="dialog"], [role="alertdialog"], [aria-modal="true"]'
    ).some(el => {
      const rect = el.getBoundingClientRect();
      return rect.width > 1 && rect.height > 1 && opaqueEnough(el) &&
        !el.closest('[hidden], [aria-hidden="true"], [inert]');
    })) return 'OVERLAY';
  return null;
};
const dotSurfaceBlocked = (readbackOnly = false) => dotSurfaceFailure(readbackOnly) !== null;
const unobstructed = (el, requireHit = true) => {
  if (el.matches(':disabled') || el.closest(
      '[inert], [hidden], [aria-hidden="true"], [aria-disabled="true"], [aria-busy="true"]')) return false;
  const style = getComputedStyle(el);
  if (!style || style.visibility !== 'visible' || style.display === 'none' ||
      style.pointerEvents === 'none' || style.contentVisibility === 'hidden' || !opaqueEnough(el)) return false;
  const rect = el.getBoundingClientRect();
  if (!rect || rect.width <= 0 || rect.height <= 0) return false;
  if (!requireHit) return true;
  const hit = document.elementFromPoint(rect.left + rect.width / 2, rect.top + rect.height / 2);
  return !!hit && el.contains(hit);
};
const editorCenterHit = (box, allowOffViewport = false) => {
  const rect = box.getBoundingClientRect();
  if (!rect || rect.width <= 0 || rect.height <= 0) return false;
  const cx = rect.left + rect.width / 2, cy = rect.top + rect.height / 2;
  const hit = document.elementFromPoint(cx, cy);
  if (hit) return box.contains(hit);
  if (!allowOffViewport) return false;
  const vw = document.documentElement?.clientWidth || 0;
  const vh = document.documentElement?.clientHeight || 0;
  return vw > 0 && vh > 0 && (cx < 0 || cy < 0 || cx >= vw || cy >= vh);
};
const sendBlock = button => {
  if (button.disabled || button.getAttribute('aria-disabled') === 'true') return 'SEND_BUTTON_DISABLED';
  if (button.tagName !== 'BUTTON' || !unobstructed(button)) return 'SEND_BUTTON_UNPROVEN';
  return null;
};
const sendEnabled = button => sendBlock(button) === null;
const editableComposer = (box, requireHit = true, allowOffViewport = false) => box.isContentEditable &&
  !box.closest('[aria-readonly="true"], [readonly]') && unobstructed(box, false) &&
  (!requireHit || editorCenterHit(box, allowOffViewport));
const plainDraft = (node, inLink = false, depth = 0) => {
  if (depth > 8) return null;
  if (node.nodeType === 3) return node.textContent;
  if (node.nodeType !== 1) return null;
  if (node.tagName === 'BR') return node.childNodes.length === 0 && renderedEl(node) ? '\\n' : null;
  if (!visibleRendered(node)) return null;
  const link = node.tagName === 'A';
  if (link && inLink) return null;
  if (!link && !['SPAN', 'EM', 'STRONG', 'B', 'I'].includes(node.tagName)) return null;
  let combined = '';
  for (const child of node.childNodes) {
    const text = plainDraft(child, inLink || link, depth + 1);
    if (text === null) return null;
    combined += text;
  }
  if (link && (!/^https:\\/\\/[^\\s]+$/.test(combined) ||
      node.getAttribute('href') !== combined || node.href !== combined)) return null;
  return combined;
};
const draftContainerText = (container, depth = 0) => {
  if (depth > 8) return null;
  const nodes = [...container.childNodes];
  if (!nodes.length) return null;
  // Chromium can keep the first line inline when insertText starts in an
  // empty editor, then put subsequent lines in sibling DIVs.
  const isLineBlock = n => n.nodeType === 1 && ['P', 'DIV'].includes(n.tagName);
  const firstBlock = nodes.findIndex(isLineBlock);
  if (firstBlock >= 0) {
    if (!nodes.slice(firstBlock).every(isLineBlock)) return null;
    const lines = [];
    if (firstBlock > 0) {
      let firstLine = '';
      for (const node of nodes.slice(0, firstBlock)) {
        const text = plainDraft(node, false, depth + 1);
        if (text === null) return null;
        firstLine += text;
      }
      if (firstLine === '') return null;
      lines.push(firstLine);
    }
    for (const p of nodes.slice(firstBlock)) {
      if (!visibleRendered(p)) return null;
      const children = [...p.childNodes];
      if (children.length === 1 && children[0].nodeType === 1 &&
          children[0].tagName === 'BR' && children[0].childNodes.length === 0 && renderedEl(children[0])) {
        lines.push('');
        continue;
      }
      const text = draftContainerText(p, depth + 1);
      if (text === null) return null;
      lines.push(text);
    }
    return lines.join('\\n');
  }
  let line = '';
  for (const child of nodes) {
    const text = plainDraft(child, false, depth + 1);
    if (text === null) return null;
    line += text;
  }
  return line;
};
const equivalent = (box, draft = false) => {
  if (!draft || !nativeProjectDraft) return false;
  const text = draftContainerText(box);
  return typeof text === 'string' && text === args.text;
};
const dotBlockDisplay = style =>
  !!style && ['block', 'flex', 'grid', 'table', 'list-item', 'flow-root'].includes(style.display);
const dotFlexColumn = style =>
  !!style && ['flex', 'inline-flex'].includes(style.display) && style.flexDirection === 'column';
const dotLinkOk = (node, combined) => {
  if (!combined || /\\s/.test(combined)) return false;
  const raw = node.getAttribute('href');
  if (typeof raw !== 'string') return false;
  const fullHttps = /^https:\\/\\/[^\\s]+$/.test(combined) && raw === combined;
  const bareHost = /^[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)+(?:\\/[^\\s]*)?$/.test(combined) &&
    (raw === 'https://' + combined || raw === 'http://' + combined);
  if (!fullHttps && !bareHost) return false;
  const prop = node.href;
  if (prop === raw) return true;
  return /^https?:\\/\\/[^\\/\\s]+$/.test(raw) && prop === raw + '/';
};
const dotInlineText = (node, inLink = false, depth = 0, a10Inline = false) => {
  if (depth > 8) return null;
  if (node.nodeType === 3) return node.textContent;
  if (node.nodeType !== 1) return null;
  if (node.tagName === 'BR') return node.childNodes.length === 0 && renderedEl(node) ? '\\n' : null;
  if (!visibleRendered(node)) return null;
  const link = node.tagName === 'A';
  if (link && inLink) return null;
  if (!link && !['SPAN', 'EM', 'STRONG', 'B', 'I'].includes(node.tagName)) return null;
  if (!link && node.tagName === 'SPAN' && dotBlockDisplay(getComputedStyle(node))) return null;
  let combined = '';
  for (const child of node.childNodes) {
    const part = dotInlineText(child, inLink || link, depth + 1, a10Inline);
    if (part === null) return null;
    combined += part;
  }
  if (link && !dotLinkOk(node, combined)) return null;
  if (a10Inline && !inLink && node.tagName === 'SPAN' &&
      node.getAttribute('data-markdown-copy') === 'inline-code' &&
      node.childNodes.length === 1 && node.childNodes[0].nodeType === 3 &&
      combined === 'json ... ') {
    // The typed Wake guidance contains one frozen Markdown example.
    // Recover just its rendered delimiters; full payload equality still applies.
    const fence = String.fromCharCode(96).repeat(3);
    return fence + combined + fence;
  }
  return combined;
};
const dotContainerText = (container, depth = 0, a10Inline = false) => {
  if (depth > 8) return null;
  const nodes = [...container.childNodes];
  if (!nodes.length) return null;
  const flexCol = dotFlexColumn(getComputedStyle(container));
  const isBlockChild = n => {
    if (n.nodeType !== 1) return false;
    const style = getComputedStyle(n);
    if (['P', 'DIV'].includes(n.tagName)) {
      return !style || !['inline', 'inline-block', 'inline-flex', 'inline-grid', 'contents'].includes(style.display);
    }
    if (n.tagName === 'SPAN') return flexCol || dotBlockDisplay(style);
    return false;
  };
  if (nodes.every(isBlockChild)) {
    const lines = [];
    for (const block of nodes) {
      if (!visibleRendered(block)) return null;
      const children = [...block.childNodes];
      if (children.length === 1 && children[0].nodeType === 1 && children[0].tagName === 'BR' &&
          children[0].childNodes.length === 0 && renderedEl(children[0])) {
        lines.push('');
        continue;
      }
      const text = dotContainerText(block, depth + 1, a10Inline);
      if (text === null) return null;
      lines.push(text);
    }
    return lines.join('\\n');
  }
  let combined = '';
  for (const child of nodes) {
    const part = dotInlineText(child, false, depth + 1, a10Inline);
    if (part === null) return null;
    combined += part;
  }
  return combined;
};
const dotMessageMatches = textEl => {
  if (!visibleRendered(textEl)) return false;
  const exact = text => typeof text === 'string' && text.replace(/\\r\\n/g, '\\n') === args.text;
  if (exact(dotContainerText(textEl))) return true;
  // The raw prompt is still authoritative. Never strip markup or match substrings.
  const fence = String.fromCharCode(96).repeat(3);
  const example = '(' + fence + 'json ... ' + fence + ')';
  return typeof args.text === 'string' &&
    args.text.startsWith('[AI COMMERCE PROJECT DECISION WAKE]\\n') &&
    args.text.includes('"provenance":"LOCAL_PRODUCTION_A10_RESEARCH"') &&
    args.text.includes('A10 M00 Market Research (Brain-owned):') &&
    args.text.split(example).length === 2 &&
    textEl.querySelectorAll('[data-markdown-copy="inline-code"]').length === 1 &&
    exact(dotContainerText(textEl, 0, true));
};
const hasAncestorInside = (el, root, sel) => {
  for (let p = el.parentElement; p && p !== root && root.contains(p); p = p.parentElement) {
    if (p.matches(sel)) return true;
  }
  return false;
};
const classifyRowAuthor = (row, list) => {
  const isSelf = row.matches('.self');
  const selfAncestor = hasAncestorInside(row, list, '.self');
  let dotMsg = false;
  let anyDotMsg = false;
  let userEvidence = false;
  let positiveAssistantRole = false;
  let anyAssistantRole = false;
  let otherNonUserRole = false;
  let unknownAuthor = false;
  const checkNode = (node, inRowScope, inDecoration) => {
    if (node.getAttribute('data-dot-message') !== null) {
      anyDotMsg = true;
      if (!inDecoration) dotMsg = true;
    }
    if (node.getAttribute('data-user-message-bubble') !== null) {
      userEvidence = true;
    }
    for (const attr of DOT_AUTHOR_ATTRS) {
      const raw = node.getAttribute(attr);
      if (raw === null) continue;
      const norm = raw.trim().toLowerCase();
      if (norm === 'user') userEvidence = true;
      else if (norm === 'assistant') {
        anyAssistantRole = true;
        if (!inDecoration) positiveAssistantRole = true;
      } else if (DOT_OTHER_NON_USER_ROLES.has(norm)) otherNonUserRole = true;
      else unknownAuthor = true;
    }
    const roleRaw = node.getAttribute('data-role');
    if (roleRaw !== null) {
      const norm = roleRaw.trim().toLowerCase();
      if (norm === 'user') userEvidence = true;
      else if (norm === 'assistant') {
        anyAssistantRole = true;
        if (!inDecoration) positiveAssistantRole = true;
      } else if (DOT_OTHER_NON_USER_ROLES.has(norm)) otherNonUserRole = true;
      else if (inRowScope || norm === '' || DOT_OWNER_LIKE_ROLES.has(norm)) unknownAuthor = true;
    }
  };
  checkNode(row, true, false);
  for (let p = row.parentElement; p && p !== list && list.contains(p); p = p.parentElement) {
    checkNode(p, true, false);
  }
  for (const node of row.querySelectorAll(DOT_AUTHOR_SCOPE_SEL)) {
    const inDeco = node.matches(DOT_DECORATION_CONTROL_SEL) || !!node.closest(DOT_DECORATION_CONTROL_SEL);
    const inRowScope = node.matches('.message-body');
    checkNode(node, inRowScope, inDeco);
  }
  const positiveAssistant = (dotMsg || positiveAssistantRole) && !userEvidence && !selfAncestor &&
    !otherNonUserRole && !unknownAuthor;
  return {
    isSelf, selfAncestor, dotMsg, anyDotMsg, userEvidence,
    positiveAssistantRole, anyAssistantRole, otherNonUserRole, unknownAuthor,
    positiveAssistant,
  };
};
const isStrayUserOrUnknownAuthorNode = node => {
  if (node.getAttribute('data-user-message-bubble') !== null) return true;
  for (const attr of DOT_AUTHOR_ATTRS) {
    const raw = node.getAttribute(attr);
    if (raw === null) continue;
    const norm = raw.trim().toLowerCase();
    if (norm === 'user' || (!DOT_OTHER_NON_USER_ROLES.has(norm) && norm !== 'assistant')) return true;
  }
  const roleRaw = node.getAttribute('data-role');
  if (roleRaw !== null) {
    const norm = roleRaw.trim().toLowerCase();
    if (DOT_OWNER_LIKE_ROLES.has(norm)) return true;
  }
  return false;
};
const dotCanonicalRowBody = (row, fullId) => {
  const rowBodies = [...row.querySelectorAll('.message-body')];
  const markedBodies = [...row.querySelectorAll('.message-body[data-message-id]')];
  if (rowBodies.length !== 1 || markedBodies.length !== 1 || rowBodies[0] !== markedBodies[0]) return null;
  const body = markedBodies[0];
  if (body.getAttribute('data-turn-id') !== null || body.getAttribute('data-message-id') !== fullId) return null;
  return body;
};
const dotCanonicalSelfText = (row, body) => {
  const bodyTexts = [...body.querySelectorAll('.message-text[data-dot-selectable-message="true"]')];
  const rowTexts = [...row.querySelectorAll('.message-text[data-dot-selectable-message="true"]')];
  if (bodyTexts.length !== 1 || rowTexts.length !== 1 || bodyTexts[0] !== rowTexts[0]) return null;
  const textEl = bodyTexts[0];
  if (row.closest('form,textarea,input,[contenteditable],[role="textbox"],nav,header,button,[role="toolbar"]') ||
      textEl.closest('form,textarea,input,[contenteditable],[role="textbox"],nav,header,button,[role="toolbar"]')) {
    return null;
  }
  return textEl;
};
const dotCanonicalRow = (row, list, requirePositiveAssistant = false) => {
  if (!row || !list || !row.matches('article.message-row') || row.closest('.message-body') ||
      !list.contains(row) ||
      (row.parentElement && row.parentElement.closest('article.message-row')) ||
      row.querySelector('article.message-row')) return null;
  if (row.getAttribute('data-turn-id') !== null) return null;
  const fullId = row.getAttribute('data-message-id');
  const match = typeof fullId === 'string' ? DOT_FULL_ID.exec(fullId) : null;
  if (!match || !DOT_PROJ_REF.test(match[1])) return null;
  const author = classifyRowAuthor(row, list);
  const isSelf = author.isSelf;
  if (isSelf && (author.anyDotMsg || author.anyAssistantRole || author.otherNonUserRole || author.unknownAuthor)) {
    return null;
  }
  if (!isSelf && (author.selfAncestor || author.userEvidence || author.unknownAuthor ||
      (requirePositiveAssistant && !author.positiveAssistant))) {
    return null;
  }
  const body = dotCanonicalRowBody(row, fullId);
  if (!body) return null;
  let textEl = null;
  if (isSelf) {
    textEl = dotCanonicalSelfText(row, body);
    if (!textEl) return null;
  } else if ([...row.querySelectorAll('.message-text[data-dot-selectable-message="true"]')]
      .some(mt => !body.contains(mt))) {
    return null;
  }
  return {row, body, textEl, fullId, ref: match[1], isOwner: isSelf, author};
};
const isCanonicalReplyNavigation = (el, owner) => {
  if (!owner || !el.matches('button.reply-reference.reply-chain-reference[type="button"]') ||
      el.getAttribute('data-turn-id') !== null) return false;
  if (el.closest('article.message-row') !== owner.row ||
      owner.body.contains(el) || el.contains(owner.body) ||
      el.querySelector('[data-message-id],[data-turn-id],article.message-row,.message-body,.message-text[data-dot-selectable-message="true"]')) {
    return false;
  }
  const refId = el.getAttribute('data-message-id');
  if (!DOT_FULL_ID.test(refId || '')) return false;
  return refId !== owner.fullId &&
    refId.split('~', 2).join('~') === owner.fullId.split('~', 2).join('~');
};
const isOwnedHistoryImageControl = (el, owner) => {
  if (!owner || el.getAttribute('data-turn-id') !== null) return false;
  const surface = el.parentElement;
  const attachments = surface && surface.parentElement;
  if (el.closest('article.message-row') !== owner.row ||
      el.getAttribute('data-message-id') !== owner.fullId ||
      !/^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$/.test(
        el.getAttribute('data-attachment-id') || '') ||
      !surface || !surface.matches('div.message-surface') ||
      !attachments || !attachments.matches('div.attachment-list') ||
      attachments.parentElement !== owner.body ||
      el.querySelector('[data-message-id],[data-turn-id],article.message-row,.message-body,.message-text[data-dot-selectable-message="true"]')) {
    return false;
  }
  const loaded = el.matches('button.attachment-image-card.attachment-image-trigger[type="button"]') &&
    el.getAttribute('data-action') === 'open-image' && el.getAttribute('data-message-image') === 'original';
  const loading = el.matches('div.attachment-image-card.attachment-image-loading[role="img"][aria-busy="true"]') &&
    el.getAttribute('data-action') === null && el.getAttribute('data-message-image') === null;
  return loaded || loading;
};
const dotInventory = (thread = dotThread(), allowAssistantDecorations = false) => {
  const invalid = reason => ({ok: false, ambiguous: false, reason});
  const list = dotHistoryList(thread);
  if (!list) return invalid('HISTORY_LIST');
  const allIdNodes = [...document.querySelectorAll('[data-message-id], [data-turn-id]')];
  if (allIdNodes.length > DOT_MAX_TURN_NODES) return invalid('LIMIT');
  const allRowNodes = [...document.querySelectorAll('article.message-row')];
  if (allRowNodes.length > DOT_MAX_ROWS) return invalid('LIMIT');
  for (const row of allRowNodes) {
    if (!list.contains(row)) return invalid('ROW_SCOPE');
    if (row.parentElement && row.parentElement.closest('article.message-row')) return invalid('ROW_SCOPE');
  }
  const knownIdNodes = new Set();
  const knownBodies = new Set();
  const seenFullIds = new Set();
  const seenRefs = new Set();
  const positiveAssistantRows = new Set();
  const decoratedAssistantRows = new Set();
  const rows = [];
  const refs = [];
  let duplicateRef = false;
  let invalidRowId = false;
  let invalidBody = false;
  for (const row of allRowNodes) {
    const author = classifyRowAuthor(row, list);
    const isSelf = author.isSelf;
    if (isSelf && (author.anyDotMsg || author.anyAssistantRole || author.otherNonUserRole || author.unknownAuthor)) {
      return invalid('AUTHOR');
    }
    if (!isSelf && (author.selfAncestor || author.userEvidence || author.unknownAuthor)) {
      return invalid('AUTHOR');
    }
    if (allowAssistantDecorations && !isSelf) {
      if (!author.positiveAssistant) return invalid('AUTHOR');
      positiveAssistantRows.add(row);
      const rawRowTurnId = row.getAttribute('data-turn-id');
      const rawRowMsgId = row.getAttribute('data-message-id');
      if (rawRowTurnId !== null) {
        invalidRowId = true;
        continue;
      }
      if (rawRowMsgId === null) {
        decoratedAssistantRows.add(row);
        continue;
      }
      const match = DOT_FULL_ID.exec(rawRowMsgId);
      if (!match || !DOT_PROJ_REF.test(match[1])) {
        invalidRowId = true;
        continue;
      }
      const fullId = rawRowMsgId;
      const ref = match[1];
      const body = dotCanonicalRowBody(row, fullId);
      if (!body) {
        if (seenFullIds.has(fullId) || seenRefs.has(ref)) duplicateRef = true;
        invalidBody = true;
        continue;
      }
      if (seenFullIds.has(fullId) || seenRefs.has(ref)) duplicateRef = true;
      seenFullIds.add(fullId);
      seenRefs.add(ref);
      knownIdNodes.add(row);
      knownIdNodes.add(body);
      knownBodies.add(body);
      rows.push({row, body, textEl: null, fullId, ref, isOwner: false, author});
      continue;
    }
    if (row.getAttribute('data-turn-id') !== null) return invalid('ROW_ID');
    const fullId = row.getAttribute('data-message-id');
    if (typeof fullId !== 'string') return invalid('ROW_ID');
    const match = DOT_FULL_ID.exec(fullId);
    if (!match) return invalid('ROW_ID');
    const ref = match[1];
    if (!DOT_PROJ_REF.test(ref)) return invalid('ROW_ID');
    const body = dotCanonicalRowBody(row, fullId);
    if (!body) return invalid('BODY');
    if (seenFullIds.has(fullId) || seenRefs.has(ref)) duplicateRef = true;
    seenFullIds.add(fullId);
    seenRefs.add(ref);
    knownIdNodes.add(row);
    knownIdNodes.add(body);
    knownBodies.add(body);
    let textEl = null;
    if (isSelf) {
      textEl = dotCanonicalSelfText(row, body);
      if (!textEl) return invalid('TEXT_SCOPE');
    }
    rows.push({row, body, textEl, fullId, ref, isOwner: isSelf, author});
  }
  const byRow = new Map(rows.map(r => [r.row, r]));
  for (const selfRow of document.querySelectorAll('.message-row.self')) {
    if (!byRow.has(selfRow)) return invalid('ROW_SCOPE');
  }
  for (const node of thread.querySelectorAll(DOT_AUTHOR_SCOPE_SEL)) {
    if (!isStrayUserOrUnknownAuthorNode(node)) continue;
    const owner = byRow.get(node.closest('article.message-row'));
    if (!owner || !owner.isOwner) return invalid('AUTHOR');
  }
  const userRoomPrefixes = new Set(
    rows.filter(r => r.isOwner).map(r => r.fullId.split('~', 2).join('~'))
  );
  const allRoomPrefixes = new Set(rows.map(r => r.fullId.split('~', 2).join('~')));
  let hasForeignAssistantRoom = false;
  for (const r of rows) {
    const prefix = r.fullId.split('~', 2).join('~');
    if (r.isOwner || !allowAssistantDecorations) {
      refs.push(r.ref);
    } else {
      const sameRoom = userRoomPrefixes.size > 0
        ? userRoomPrefixes.has(prefix)
        : allRoomPrefixes.size === 1;
      if (sameRoom) refs.push(r.ref);
      else hasForeignAssistantRoom = true;
    }
  }
  const allBodyNodes = [...document.querySelectorAll('.message-body')];
  if (allBodyNodes.length > DOT_MAX_ROWS) return invalid('LIMIT');
  for (const body of allBodyNodes) {
    if (knownBodies.has(body)) continue;
    if (allowAssistantDecorations) {
      const ownerRow = body.closest('article.message-row');
      if (ownerRow && decoratedAssistantRows.has(ownerRow) &&
          body.getAttribute('data-message-id') === null &&
          body.getAttribute('data-turn-id') === null) continue;
    }
    invalidBody = true;
  }
  for (const mt of document.querySelectorAll('.message-text[data-dot-selectable-message="true"]')) {
    const ownerBody = mt.closest('.message-body');
    if (ownerBody && knownBodies.has(ownerBody)) continue;
    if (allowAssistantDecorations) {
      const ownerRow = mt.closest('article.message-row');
      if (ownerRow && decoratedAssistantRows.has(ownerRow)) continue;
    }
    return invalid('TEXT_SCOPE');
  }
  // Native reply-chain buttons point to earlier turns (including off-page turns).
  // They render beside the message body, not as independent history rows.
  const roomPrefixes = userRoomPrefixes.size > 0 ? userRoomPrefixes : allRoomPrefixes;
  const isReplyNavigationRef = el => {
    const hostRow = el.closest('article.message-row');
    const owner = byRow.get(hostRow);
    if (owner) return isCanonicalReplyNavigation(el, owner);
    if (!el.matches('button.reply-reference.reply-chain-reference[type="button"]') ||
        el.getAttribute('data-turn-id') !== null) return false;
    const refId = el.getAttribute('data-message-id');
    if (!DOT_FULL_ID.test(refId || '')) return false;
    if (allowAssistantDecorations && hostRow && decoratedAssistantRows.has(hostRow)) {
      if (el.closest('.message-body')) return false;
      return roomPrefixes.size > 0 && roomPrefixes.has(refId.split('~', 2).join('~'));
    }
    return false;
  };
  // Native history image cards are presentation controls for their own
  // message, not turns. The live Dot renders both the loaded image button
  // and its loading placeholder with the same full ID as the containing
  // article/body. Accept only those two observed shapes inside the exact
  // attachment-list; never exempt arbitrary descendant IDs or turn aliases.
  const isOwnedHistoryImageRef = el =>
    isOwnedHistoryImageControl(el, byRow.get(el.closest('article.message-row')));
  const collidesKnown = el => {
    for (const attr of ['data-message-id', 'data-turn-id']) {
      const val = el.getAttribute(attr);
      if (typeof val === 'string') {
        const m = DOT_FULL_ID.exec(val);
        const projected = m ? m[1] : val;
        if (seenFullIds.has(val) || seenRefs.has(val) || seenRefs.has(projected)) return true;
      }
    }
    return false;
  };
  const isAssistantDecorationRef = el => {
    if (!allowAssistantDecorations || el.getAttribute('data-turn-id') !== null) return false;
    if (el.matches('article.message-row, .message-body, .message-text')) return false;
    if (el.querySelector('article.message-row, .message-body, .message-text[data-dot-selectable-message="true"]')) return false;
    const hostRow = el.closest('article.message-row');
    if (!hostRow || !positiveAssistantRows.has(hostRow) || collidesKnown(el)) return false;
    const val = el.getAttribute('data-message-id');
    if (typeof val !== 'string' || !val.length) return false;
    const isTurnId = DOT_FULL_ID.test(val) || DOT_PROJ_REF.test(val);
    if (el.matches('button[type="button"]')) return true;
    if (!isTurnId && (el.getAttribute('data-attachment-id') !== null || el.matches('span, div, img, figure'))) return true;
    return false;
  };
  let strayDuplicateRef = false;
  let hasOutOfScopeId = false;
  for (const el of allIdNodes) {
    if (knownIdNodes.has(el) || isReplyNavigationRef(el) || isOwnedHistoryImageRef(el) ||
        isAssistantDecorationRef(el)) continue;
    hasOutOfScopeId = true;
    if (collidesKnown(el)) strayDuplicateRef = true;
  }
  if (duplicateRef || strayDuplicateRef) return {ok: false, ambiguous: true};
  if (invalidRowId || hasForeignAssistantRoom) return invalid('ROW_ID');
  if (invalidBody) return invalid('BODY');
  if (hasOutOfScopeId) return invalid('STRAY_ID');
  return {ok: true, list, rows, refs};
};
const dotUserInventory = (thread = dotThread()) => dotInventory(thread, true);
const turnRefs = () => {
  if (dotSurfaceBlocked(false)) return false;
  const inv = dotUserInventory();
  if (!inv.ok) return false;
  return [...inv.refs];
};
const matches = (inv = dotUserInventory()) =>
  inv.ok ? inv.rows.filter(r => r.isOwner && dotMessageMatches(r.textEl)) : [];
const inspectComposer = (expectText = false, detail = false, allowOffViewport = false) => {
  const surface = reason => detail ? reason : 'SURFACE_UNPROVEN';
  if (!sameDocument()) return detail ? 'DOCUMENT' : 'TARGET_PAGE_CHANGED';
  if (!sameRoute()) return detail ? 'ROUTE' : 'TARGET_PAGE_CHANGED';
  if (!projectMatches()) return surface('AUTHORITY');
  if (!accountMatches()) return detail ? 'ACCOUNT' : 'ACCOUNT_UNPROVEN';
  const surfaceFailure = dotSurfaceFailure(false);
  if (surfaceFailure === 'AUTH') return detail ? 'AUTH' : 'PROJECT_AUTH_SURFACE';
  if (visible(args.stop).length || visible(DOT_EXTRA_STOP_SEL).length)
    return detail ? 'GENERATION' : 'GENERATION_ACTIVE';
  if (surfaceFailure !== null) return surface(surfaceFailure);
  const thread = dotThread();
  if (!thread) return surface('THREAD');
  // Use thread + exact unique history region solely to separate composer controls.
  const list = dotHistoryList(thread);
  if (!list) return surface('INVENTORY_HISTORY_LIST');
  // The exact Dot and its unique marked composer own the controls. Responsive
  // wrapper, footer and editor decoration are not required for a usable composer.
  const roots = visible(DOT_ROOT_SEL);
  if (roots.length !== 1) return surface('COMPOSER');
  const root = roots[0];
  if (!thread.contains(root) || root === thread || !visibleRendered(root) ||
      visible('[data-codex-composer-root]').some(el => el !== root && thread.contains(el))) return surface('COMPOSER');
  const region = dotComposerRegion(thread, list, root);
  if (!region) return surface('COMPOSER');
  const wrap = root.closest(DOT_WRAP_SEL) || root;
  if (!thread.contains(wrap) || wrap === thread || wrap.closest('form')) return surface('COMPOSER');
  const editors = visible(DOT_EDITOR_SEL);
  if (editors.length !== 1) return surface('EDITOR_COUNT');
  const box = editors[0];
  if (box.id === 'prompt-textarea' || box === root || !root.contains(box) ||
      box.closest('form')) return surface('COMPOSER');
  const otherEditables = visible('[contenteditable="true"], [contenteditable=""], [contenteditable="plaintext-only"], textarea')
    .filter(el => el !== box && (wrap.contains(el) || thread.contains(el)));
  if (otherEditables.length) return surface('COMPOSER');
  if (box.getAttribute('aria-disabled') === 'true') return surface('COMPOSER');
  // Check baseline non-pointer editability/identity before draft classification.
  if (!editableComposer(box, false)) return surface('EDITOR_BLOCKED');
  const original = box.textContent || '';
  if (expectText ? !equivalent(box, true) : original !== '') return 'DRAFT_PRESENT';
  // Draft controls may be siblings of the marked composer without a wrapper.
  // Scope semantic controls to this thread, excluding its verified history.
  const extraDrafts = [...thread.querySelectorAll(DOT_DRAFT_EDITOR_SEL)]
    .filter(el => el !== box && !box.contains(el) && !list.contains(el));
  for (const el of extraDrafts) {
    const val = dotDraftText(el);
    if (val !== '' && !(expectText && wrap.contains(el) && val === args.text)) return 'DRAFT_PRESENT';
  }
  if ([...thread.querySelectorAll('input[type="file"], ' + DOT_DRAFT_CHIP_SEL)].some(
        el => dotDraftAttachment(el, list))) return 'DRAFT_PRESENT';
  if (dotComposerMedia(region, list)) return 'DRAFT_PRESENT';
  const buttons = visible(sendSel).filter(button => root.contains(button) && visibleRendered(button));
  if (buttons.length > 1) return expectText && nativeProjectDraft ? 'SEND_BUTTON_AMBIGUOUS' : surface('SEND_CONTROL');
  if (!expectText && buttons.length) {
    const button = buttons[0];
    if (button.tagName !== 'BUTTON' || !opaqueEnough(button)) return surface('SEND_CONTROL');
    if (!button.disabled && button.getAttribute('aria-disabled') !== 'true') return 'DRAFT_PRESENT';
  }
  // Center-hit check runs after draft classification; never bypass genuine occlusion.
  if (!(expectText && nativeProjectDraft) && !editorCenterHit(box, allowOffViewport)) {
    return surface('EDITOR_BLOCKED');
  }
  return {box, buttons, thread, root, list};
};
const inspect = (expectText = false, detail = false, allowOffViewport = false) => {
  const surface = reason => detail ? reason : 'SURFACE_UNPROVEN';
  const composer = inspectComposer(expectText, detail, allowOffViewport);
  if (typeof composer === 'string') return composer;
  const inv = dotUserInventory(composer.thread);
  if (!inv.ok) return surface(inv.ambiguous ? 'INVENTORY_AMBIGUOUS' : 'INVENTORY_' + inv.reason);
  return {...composer, inventory: inv};
};
const readyProjectSend = () => {
  const result = inspect(true);
  if (typeof result === 'string') return result;
  if (matches(result.inventory).length) return 'SURFACE_UNPROVEN';
  if (!result.buttons.length) return 'SEND_BUTTON_ABSENT';
  const button = result.buttons[0];
  return sendBlock(button) || button;
};
const dotProve = () => {
  if (!sameDocument() || !sameRoute() || !projectMatches() || !accountMatches() || dotSurfaceBlocked(true)) {
    return false;
  }
  if (!Array.isArray(args.priorRefs) || args.priorRefs.length > DOT_MAX_ROWS ||
      new Set(args.priorRefs).size !== args.priorRefs.length ||
      args.priorRefs.some(ref => typeof ref !== 'string' || !DOT_PROJ_REF.test(ref))) {
    return false;
  }
  const inv = dotUserInventory();
  if (!inv.ok) return inv.ambiguous ? 'AMBIGUOUS DOT TURN' : false;
  const matched = inv.rows.filter(r => r.isOwner && dotMessageMatches(r.textEl));
  if (matched.length > 1) return 'AMBIGUOUS DOT TURN';
  if (matched.length !== 1) return false;
  const candidate = matched[0];
  if (!DOT_PROJ_REF.test(candidate.ref) || /^localui-[0-9a-f]{56}$/.test(candidate.ref) ||
      args.priorRefs.includes(candidate.ref)) return false;
  return candidate.ref;
};
"""


def _guard_script(*, dot: bool = False) -> str:
    if dot:
        return _dot_guard_script()
    native_draft = (
        "!args.project && args.dotTarget === true && args.nativeProjectSend === true"
        if dot else "args.project && args.directProject && args.nativeProjectSend"
    )
    fresh_surface = (
        "false"
        if dot else "nativeProjectDraft && args.reservedNewChat === true && args.directFreshSurface === true"
    )
    project_matches = (
        "const projectMatches = () => args.project === false && args.dotTarget === true &&\n"
        " typeof args.documentClock === 'number' && args.documentClock > 0;"
        if dot else """const projectMatches = () => {
 if (!args.project) return true;
 if (!args.projectHome) return !!args.account_id;
 if (args.directProject && args.url === args.projectHome) return true;
 if (args.reservedNewChat) return args.directProject && directProjectChat();
 return projectSelection(args.projectHome);
};"""
    )
    refs_helper = (
        """const sameRefs = (refs, expected) => {
 if (!Array.isArray(refs) || !Array.isArray(expected) || refs.length !== expected.length) return false;
 const actual = [...refs].sort(), wanted = [...expected].sort();
 return actual.every((ref, index) => ref === wanted[index]);
};
const refsOk = () => {
 const refs = turnRefs();
 return !!refs && projectMatches() && sameRefs(refs, args.standbyRefs);
};
"""
        if dot else ""
    )
    auth_scope = "args.dotTarget === true" if dot else "args.directProject"
    complete_scope = "args.dotTarget === true" if dot else "args.project"
    ready_refs = (
        "if (matches().length || !refsOk()) return 'SURFACE_UNPROVEN';"
        if dot else "const refs = turnRefs();\n if (matches().length || !refs || refs.length) return 'SURFACE_UNPROVEN';"
    )
    return _PROJECT_LINK_NORMALIZATION + """
const visible = sel => [...document.querySelectorAll(sel)].filter(
 e => e.getClientRects().length > 0 && getComputedStyle(e).visibility === 'visible');
const composerSel = args.composer, sendSel = args.send;
const nativeProjectDraft = """ + native_draft + """;
const directFreshSurface = """ + fresh_surface + """;
const directProjectHome = href => typeof href === 'string' &&
  (href === args.projectHome || href === args.projectHome + '/');
const visibleTextNode = node => node.getClientRects().length &&
  getComputedStyle(node).visibility === 'visible';
const visibleDraftNode = node => visibleTextNode(node) && opaqueEnough(node) &&
  !node.closest('[hidden], [aria-hidden="true"], [inert]');
const plain = (node, projectDraft, inLink = false) => {
 if(node.nodeType === 3) return node.textContent;
 if(node.nodeType !== 1) return null;
 if(projectDraft && !visibleDraftNode(node)) return null;
 if(node.tagName === 'BR') return '\\n';
 const link = projectDraft && node.tagName === 'A';
 if(link && inLink) return null;
 if(!link && !['SPAN','EM','STRONG','B','I'].includes(node.tagName)) return null;
 if(!projectDraft && !visibleTextNode(node)) return null;
 let combined='';
 for(const child of node.childNodes){
   const text=plain(child, projectDraft, inLink || link);
   if(text===null) return null;
   combined+=text;
 }
 if(link && (!/^https:\\/\\/[^\\s]+$/.test(combined) ||
    node.getAttribute('href') !== combined || node.href !== combined)) return null;
 return combined;
};
const equivalent = (box, draft = false) => {
 const projectDraft = draft && nativeProjectDraft;
 const same = text => typeof text === 'string' &&
    (projectDraft ? text : text.replace(/\\r\\n/g,'\\n')) === args.text;
 if(!projectDraft && same(box.innerText) && same(box.textContent)) return true;
 const nodes=[...box.childNodes];
 if(!nodes.length) return false;
 if(nodes.length === 1 && nodes[0].nodeType === 3)
   return same(nodes[0].textContent);
 // ChatGPT's contenteditable can wrap each line in a P/DIV and can insert
 // inline SPAN elements. Reconstruct only visible, allowlisted DOM nodes
 // and compare the WHOLE exact string; never accept substrings or prefixes.
 const blocks = nodes.every(n => n.nodeType === 1 && ['P','DIV'].includes(n.tagName));
 if(!blocks && !projectDraft) return false;
 const lines=[];
 for(const p of blocks ? nodes : [box]){
   if(blocks && !(projectDraft ? visibleDraftNode(p) : visibleTextNode(p))) return false;
   let line='';
   for(const child of p.childNodes){
     const text=plain(child, projectDraft);
     if(text===null) return false;
     line+=text;
   }
   lines.push(line);
 }
 return same(lines.join('\\n'));
};
const matches = () => {
 if (args.documentClock) {
   const roles = [...document.querySelectorAll('main [data-message-author-role="user"]')];
   const bubbles = [...document.querySelectorAll('main [data-user-message-bubble]')];
   const candidates = [...roles, ...bubbles.filter(e => !e.closest('[data-message-author-role="user"]'))];
   return candidates.filter(e => e.textContent.replace(/\\r\\n/g,'\\n') === args.text || equivalent(e));
 }
 const roles = visible('[data-message-author-role="user"]');
 const candidates = roles.length ? roles : visible('[data-user-message-bubble]');
 return candidates.filter(e => e.textContent.replace(/\\r\\n/g,'\\n') === args.text);
};
const sameDocument = () => !args.documentClock || performance.timeOrigin === args.documentClock;
const sameRoute = () => {
 if (directFreshSurface) return args.url === args.projectHome && directProjectHome(location.href);
 return args.documentClock ? location.href === args.url :
   location.href.replace(/\\/$/,'') === args.url;
};
const projectLinks = () => visible('a[href]').filter(link => link.innerText.trim() === 'AI COMMERCE');
// home is the canonical URL from the validated Project selection.
const projectSelection = (home, links = projectLinks()) =>
 links.length > 0 && links.every(link => normalizeProjectLocation(exactLinkHref(link), true) === home) &&
 (location.href !== home || links.some(link => ['page', 'true'].includes(link.getAttribute('aria-current'))));
const directProjectChat = () => {
 const base = args.projectHome.slice(0, -'/project'.length);
 const canonical = args.canonicalChatUrl;
 if (!canonical?.startsWith(base + '/c/')) return false;
 const id = canonical.slice(base.length + 3);
 return /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/.test(id) &&
   (args.url === canonical || args.url === base + '-ai-commerce/c/' + id);
};
""" + project_matches + """
const accountMatches = () => {
 if (!args.account_id) return true;
 const accounts = document.querySelectorAll('[data-account-id]');
 return accounts.length === 1 && accounts[0].getAttribute('data-account-id') === args.account_id;
};
const opaqueEnough = el => {
 for (let node = el; node; node = node.parentElement) {
   if (getComputedStyle(node).opacity === '0') return false;
 }
 return true;
};
const verificationSelector = 'input[autocomplete="one-time-code"], input[type="password"], form[action^="/auth/"]';
const verificationAndActivity = readbackOnly => verificationSelector +
  (readbackOnly ? '' : ', main[aria-busy="true"], main [role="progressbar"]');
const authBlocked = () => visible(args.login).length || visible(args.work).length ||
  visible(verificationSelector).length;
const surfaceBlocked = (readbackOnly = false) => visible('main').length !== 1 || visible(args.login).length ||
  visible(args.work).length || (args.documentClock && (visible(verificationAndActivity(readbackOnly)).length || visible(
    'dialog[open], [role="dialog"], [role="alertdialog"], [aria-modal="true"], [role="alert"], iframe'
  ).some(el => {
    const rect = el.getBoundingClientRect();
    return rect.width > 1 && rect.height > 1 && opaqueEnough(el);
  })));
const unobstructed = (el, requireHit = true) => {
 if (el.matches(':disabled') || el.closest(
     '[inert], [hidden], [aria-hidden="true"], [aria-disabled="true"], [aria-busy="true"]')) return false;
 const style = getComputedStyle(el);
 if (style.visibility !== 'visible' || style.pointerEvents === 'none' || !opaqueEnough(el)) return false;
 if (!requireHit) return true;
 const rect = el.getBoundingClientRect();
 const hit = document.elementFromPoint(rect.left + rect.width / 2, rect.top + rect.height / 2);
 return !!hit && el.contains(hit);
};
const sendBlock = button => {
 if (button.disabled || button.getAttribute('aria-disabled') === 'true') return 'SEND_BUTTON_DISABLED';
 if (args.documentClock && (button.tagName !== 'BUTTON' || !unobstructed(button))) return 'SEND_BUTTON_UNPROVEN';
 return null;
};
const sendEnabled = button => sendBlock(button) === null;
const editableComposer = (box, requireHit = true) => box.isContentEditable &&
  !box.closest('[aria-readonly="true"]') && unobstructed(box, requireHit);
const turnNodes = () => document.querySelectorAll('[data-message-id], [data-turn-id]');
const turnRefs = () => {
 const nodes = turnNodes();
 if (nodes.length > 4096) return false;
 if (args.project && (nodes.length || document.querySelector(
    'main [data-message-author-role], main [data-user-message-bubble]'))) return false;
 const refs = new Set();
 for (const node of nodes) {
   for (const attr of ['data-message-id', 'data-turn-id']) {
     const ref = node.getAttribute(attr);
     if (ref && /^[0-9a-zA-Z._-]{1,64}$/.test(ref)) refs.add(ref);
   }
 }
 return [...refs];
};
""" + refs_helper + """const inspect = (expectText = false) => {
 if (!sameDocument() || !sameRoute()) return 'TARGET_PAGE_CHANGED';
 if (!projectMatches()) return 'SURFACE_UNPROVEN';
 if (!accountMatches()) return 'ACCOUNT_UNPROVEN';
 if (""" + auth_scope + """ && authBlocked()) return 'PROJECT_AUTH_SURFACE';
 if (directFreshSurface) {
   if (document.readyState !== 'interactive' && document.readyState !== 'complete') return 'SURFACE_UNPROVEN';
   if (visible('dialog[open], [role="dialog"], [role="alertdialog"], [aria-modal="true"]').some(el => {
     const rect = el.getBoundingClientRect();
     return rect.width > 1 && rect.height > 1 && opaqueEnough(el);
   })) return 'SURFACE_UNPROVEN';
 } else if (surfaceBlocked() || (""" + complete_scope + """ && document.readyState !== 'complete')) {
   return 'SURFACE_UNPROVEN';
 }
 const boxes = visible(composerSel);
 if (boxes.length !== 1 || boxes[0].getAttribute('aria-disabled') === 'true')
   return 'SURFACE_UNPROVEN';
 if (visible(args.stop).length) return 'GENERATION_ACTIVE';
 const box = boxes[0];
 if (directFreshSurface) {
   const visibleMains = visible('main');
   let boxMain = box.closest('main');
   if (!boxMain) {
     for (let p = box.parentElement; p; p = p.parentElement) {
       if (p.tagName === 'MAIN') { boxMain = p; break; }
     }
   }
   if (!boxMain || !visibleMains.includes(boxMain) ||
       boxMain.getAttribute('aria-busy') === 'true' ||
       visible('main[aria-busy="true"]').includes(boxMain)) return 'SURFACE_UNPROVEN';
 }
 if (args.documentClock && !editableComposer(box, !(expectText && nativeProjectDraft))) return 'SURFACE_UNPROVEN';
 const original = box.textContent || '';
 if (expectText ? !equivalent(box, true) : original !== '') return 'DRAFT_PRESENT';
 let form = null;
 if (directFreshSurface) {
   form = box.closest('form');
   if (!form) {
     for (let p = box.parentElement; p; p = p.parentElement) {
       if (p.tagName === 'FORM') { form = p; break; }
     }
   }
   if (!form) return 'SURFACE_UNPROVEN';
 } else {
   const forms = [];
   for(let p=box.parentElement;p;p=p.parentElement) if(p.tagName==='FORM') forms.push(p);
   if(forms.length !== 1) return 'SURFACE_UNPROVEN';
   form = forms[0];
 }
 if (args.documentClock && (
     [...form.querySelectorAll('input[type="file"]')].some(input => input.files && input.files.length) ||
     visible('form img, form video, form audio, form object, form embed, form canvas').some(
       media => form.contains(media)))) return 'DRAFT_PRESENT';
 const buttons = [...form.querySelectorAll(sendSel)].filter(
  b => b.getClientRects().length && getComputedStyle(b).visibility === 'visible');
 if (buttons.length > 1) return expectText && nativeProjectDraft ? 'SEND_BUTTON_AMBIGUOUS' : 'SURFACE_UNPROVEN';
 if (args.documentClock && !expectText && !directFreshSurface && buttons.some(
     b => !b.disabled && b.getAttribute('aria-disabled') !== 'true')) return 'DRAFT_PRESENT';
 return {box, buttons};
};
const readyProjectSend = () => {
 const result = inspect(true);
 if (typeof result === 'string') return result;
 """ + ready_refs + """
 if (!result.buttons.length) return 'SEND_BUTTON_ABSENT';
 const button = result.buttons[0];
 return sendBlock(button) || button;
};
"""


_GUARD = _guard_script()
_DOT_GUARD = _guard_script(dot=True)
_ARGS = {
    "composer": _COMPOSER, "send": _SEND, "stop": _STOP,
    "login": _LOGIN, "work": _WORK,
}

_PROJECT_LINK_EVIDENCE = """
const canonicalLocations = activation => [...new Set(
  [...document.querySelectorAll('link[rel="canonical"][href]')].map(
    node => normalizeProjectLocation(exactLinkHref(node), activation)))];
const projectNavigationLinks = () => [...document.querySelectorAll('nav a[href], aside a[href]')].filter(
  node => !node.closest('main [data-message-author-role], main [data-user-message-bubble]'));
const exactProjectConversation = (canonical, observed, activation = false) => {
  const current = normalizeProjectLocation(observed, activation);
  const uuid = canonical.split('/').pop();
  const links = projectNavigationLinks().filter(
    node => typeof node.href === 'string' &&
      node.href.split(/[?#]/, 1)[0].replace(/\\/$/, '').endsWith('/c/' + uuid));
  const hrefs = links.map(node => normalizeProjectLocation(exactLinkHref(node), activation));
  const locations = canonicalLocations(activation);
  return hrefs.includes(canonical) && hrefs.every(href => href === canonical || href === current) &&
    locations.length <= 1 && locations.every(href => href === canonical || href === current);
};
"""
_PROJECT_ALIAS_ASSOCIATION = "(args) => { " + _GUARD + _PROJECT_LINK_EVIDENCE + """
  return sameDocument() && sameRoute() && projectMatches() && accountMatches() && !surfaceBlocked() &&
    projectNavigationLinks().some(node => node.innerText?.trim() === 'AI COMMERCE' &&
      exactLinkHref(node) === args.projectHome) &&
    exactProjectConversation(args.canonicalChatUrl, args.url);
}"""

_PROJECT_BUBBLE_CANDIDATES = """
const projectBubbles = 'main [data-user-message-bubble]';
const collapsedText = args.text.replace(/\\n/g,'');
const competingText = el => {
   const raw = el.textContent.replace(/\\r\\n/g,'\\n');
   return raw === args.text || raw === collapsedText || equivalent(el);
};
"""

_CHECK_BODY = """
 const result = inspect();
 if (typeof result === 'string') return result;
 if (matches().length) return 'OUTBOUND_ALREADY_PRESENT';
 return 'READY';
"""
_CHECK = "(args) => { " + _GUARD + _CHECK_BODY + "}"
# Only the existing, fixed inspector predicates may leave the browser. These
# codes are diagnostic only; the native caller retains the same HOLD behavior.
_DOT_SURFACE_FAILURES = frozenset({
    "AUTHORITY", "THREAD", "BUSY", "OVERLAY", "INVENTORY_HISTORY_LIST",
    "INVENTORY_LIMIT", "INVENTORY_ROW_SCOPE", "INVENTORY_ROW_ID", "INVENTORY_BODY",
    "INVENTORY_AUTHOR", "INVENTORY_TEXT_SCOPE", "INVENTORY_STRAY_ID",
    "INVENTORY_AMBIGUOUS", "COMPOSER", "EDITOR_COUNT", "EDITOR_BLOCKED", "SEND_CONTROL",
})
_DOT_SURFACE_FAILURE_CODES = frozenset("DOT_SURFACE_" + code for code in _DOT_SURFACE_FAILURES)
_DOT_SURFACE_FAILURE_STEPS = {
    code: "T04_" + code for code in _DOT_SURFACE_FAILURE_CODES
}
# A single final, read-only observation after native readiness has timed out.
# READY means only that the late sample is ready, never permission to Send.
_DOT_READY_TIMEOUT_DIAGNOSTIC_CODES = _DOT_SURFACE_FAILURE_CODES | frozenset({
    "READY", "DRAFT_PRESENT", "SURFACE_UNPROVEN", "SEND_BUTTON_ABSENT",
    "SEND_BUTTON_DISABLED", "SEND_BUTTON_AMBIGUOUS", "SEND_BUTTON_UNPROVEN",
    "TARGET_PAGE_CHANGED", "ACCOUNT_UNPROVEN", "PROJECT_AUTH_SURFACE",
    "GENERATION_ACTIVE", "OUTBOUND_ALREADY_PRESENT",
})
_DOT_READY_TIMEOUT_DIAGNOSTIC_STEPS = {
    code: "T07_DOT_READY_TIMEOUT_" + ("LATE_READY" if code == "READY" else code)
    for code in _DOT_READY_TIMEOUT_DIAGNOSTIC_CODES
}
_DOT_SNAPSHOT_BODY = '''
 const result = inspect(false, false, true);
 if (result === 'SURFACE_UNPROVEN' && args.snapshotSurfaceDetails === true) {
   const reason = inspect(false, true, true);
   if (typeof reason === 'string' && (
       /^(AUTHORITY|THREAD|BUSY|OVERLAY|INVENTORY_HISTORY_LIST|INVENTORY_LIMIT|INVENTORY_ROW_SCOPE|INVENTORY_ROW_ID|INVENTORY_BODY|INVENTORY_AUTHOR|INVENTORY_TEXT_SCOPE|INVENTORY_STRAY_ID|INVENTORY_AMBIGUOUS|COMPOSER|EDITOR_COUNT|EDITOR_BLOCKED|SEND_CONTROL)$/.test(reason)))
     return 'DOT_SURFACE_' + reason;
 }
 if (typeof result === 'string') return result;
 if (matches(result.inventory).length) return 'OUTBOUND_ALREADY_PRESENT';
 return args.snapshotRefs ? result.inventory.refs : 'READY';
'''
_DOT_CHECK = "(args) => { " + _DOT_GUARD + _DOT_SNAPSHOT_BODY + "}"
# Read-only W4 owner binding probe. The caller must have independently
# authenticated the historical owner USER ref before invoking this probe.
# No prompt, content, DOM mutation, navigation or Send is involved.
_A03_DOT_OWNER_ACCOUNT = "(args) => { " + _DOT_GUARD + """
  if (!sameRoute() || !sameDocument() || !projectMatches() || dotSurfaceBlocked(true) ||
      !DOT_PROJ_REF.test(args.ownerUserRef || '')) return null;
  const markers = [...document.querySelectorAll('[data-account-id]')];
  if (markers.length !== 1) return null;
  const account = markers[0].getAttribute('data-account-id');
  if (typeof account !== 'string' || !/^[A-Za-z0-9_.:@-]{1,256}$/.test(account)) return null;
  const inv = dotUserInventory();
  if (!inv.ok) return null;
  const rows = inv.rows.filter(r => r.ref === args.ownerUserRef);
  if (rows.length !== 1 || !rows[0].isOwner || !visibleRendered(rows[0].row) ||
      !visibleRendered(rows[0].textEl)) return null;
  return account;
}"""


# Dot currently exposes an authenticated private-room USER row but no literal
# login account attribute. This is a separate, explicitly weaker observation:
# never return a synthetic account ID and never grant Send from this probe.
_A03_ROOM_PROBE_FAILURES = (
    "ROUTE", "DOCUMENT", "SURFACE", "PROBE_INVALID", "ACCOUNT_MARKER",
    "INVENTORY", "ANCHOR_NOT_VISIBLE", "ANCHOR_ROLE", "ANCHOR_TEXT",
)
_A03_ROOM_DIAGNOSTIC_STEPS = tuple("T05_ROOM_" + code for code in (
    *_A03_ROOM_PROBE_FAILURES, "BODY_HASH", "SAMPLES_CHANGED", "SCOPE_CHANGED", "UNVERIFIED",
))
_A03_DOT_OWNER_ROOM_BODY = """
  const roomFailure = code => args.a03RoomDiagnostic === true ? {roomFailure: code} : null;
  if (!sameRoute()) return roomFailure('ROUTE');
  if (!sameDocument()) return roomFailure('DOCUMENT');
  if (!projectMatches()) return roomFailure('ROUTE');
  if (dotSurfaceBlocked(true)) return roomFailure('SURFACE');
  if (!DOT_PROJ_REF.test(args.ownerUserRef || '')) return roomFailure('PROBE_INVALID');
  // Do not silently downgrade an available literal account identity or ambiguity.
  if (document.querySelectorAll('[data-account-id]').length) return roomFailure('ACCOUNT_MARKER');
  const inv = dotUserInventory();
  if (!inv.ok || inv.ambiguous) return roomFailure('INVENTORY');
  const rows = inv.rows.filter(r => r.ref === args.ownerUserRef);
  if (rows.length === 0) return roomFailure('ANCHOR_NOT_VISIBLE');
  if (rows.length !== 1 || !rows[0].isOwner) return roomFailure('ANCHOR_ROLE');
  if (!visibleRendered(rows[0].row) || !visibleRendered(rows[0].textEl))
    return roomFailure('ANCHOR_NOT_VISIBLE');
  const text = dotContainerText(rows[0].textEl);
  if (typeof text !== 'string' || !text.length || text.length > 16384) return roomFailure('ANCHOR_TEXT');
"""
_A03_DOT_OWNER_ROOM_TEXT = "(args) => { " + _DOT_GUARD + _A03_DOT_OWNER_ROOM_BODY + "return text;}"
_A03_DOT_OWNER_ROOM = "(args) => { " + _DOT_GUARD + """
  const observed = (() => { """ + _A03_DOT_OWNER_ROOM_BODY + """return text;})();
  return typeof observed === 'string' && typeof args.text === 'string' && observed === args.text;
}"""


def _dot_insert_body() -> str:
    return """
 const sameComposerOwner = (a, b) =>
   !!a && !!b && a.thread === b.thread && a.root === b.root;
 // Only these fixed probe outcomes leave the browser; no DOM text, IDs or URLs.
 const stopped = (phase, observed) => {
   if (observed === 'DRAFT_PRESENT') return 'DOT_INSERT_UNEXPECTED_DRAFT';
   let reason = typeof observed === 'string' ? observed :
     (matches(observed.inventory).length ? 'DUPLICATE' : null);
   if (reason === null && args.requireKnownPriorRefs === true &&
       (!Array.isArray(args.priorRefs) ||
        observed.inventory.refs.some(ref => !args.priorRefs.includes(ref)))) {
     reason = 'INVENTORY_CHANGED';
   }
   return reason === null ? null : 'DOT_INSERT_' + phase + '_' + reason;
 };
 const first = inspect(false, true, true);
 const firstStop = stopped('INITIAL', first);
 if (firstStop !== null) return firstStop;
 let box = first.box;
 let recovered = false;
 try {
   box.focus();
 } catch (_err) {
   return 'DOT_INSERT_FOCUS_IDENTITY_BLOCKED';
 }
 const afterFocus = inspect(false, true);
 const afterFocusStop = stopped('AFTER_FOCUS', afterFocus);
 if (afterFocusStop !== null) return afterFocusStop;
 if (!sameComposerOwner(first, afterFocus)) return 'DOT_INSERT_FOCUS_IDENTITY_BLOCKED';
 if (afterFocus.box !== box) {
   // At most one guarded re-resolve/refocus strictly before any browser mutation.
   recovered = true;
   box = afterFocus.box;
   if (document.activeElement !== box) {
     try {
       box.focus();
     } catch (_err) {
       return 'DOT_INSERT_FOCUS_IDENTITY_BLOCKED';
     }
   }
   const afterRecovery = inspect(false, true);
   const afterRecoveryStop = stopped('AFTER_REFOCUS', afterRecovery);
   if (afterRecoveryStop !== null) return afterRecoveryStop;
   if (!sameComposerOwner(first, afterRecovery) || afterRecovery.box !== box ||
       document.activeElement !== box) {
     return 'DOT_INSERT_FOCUS_IDENTITY_BLOCKED';
   }
 } else if (document.activeElement !== box) {
   return 'DOT_INSERT_FOCUS_IDENTITY_BLOCKED';
 }
 try {
   const select = window.getSelection();
   if (!select || typeof select.removeAllRanges !== 'function' ||
       typeof select.addRange !== 'function' || typeof document.createRange !== 'function') {
     return 'DOT_INSERT_SELECTION_BLOCKED';
   }
   const range = document.createRange();
   range.selectNodeContents(box);
   range.collapse(true);
   select.removeAllRanges();
   select.addRange(range);
   if (typeof select.rangeCount === 'number') {
     if (select.rangeCount !== 1) return 'DOT_INSERT_SELECTION_BLOCKED';
     if (typeof select.getRangeAt === 'function') {
       const active = select.getRangeAt(0);
       if (!active || (typeof active.collapsed === 'boolean' && !active.collapsed)) {
         return 'DOT_INSERT_SELECTION_BLOCKED';
       }
       if ('startContainer' in active &&
           active.startContainer !== box && (!active.startContainer || !box.contains(active.startContainer))) {
         return 'DOT_INSERT_SELECTION_BLOCKED';
       }
       if ('endContainer' in active &&
           active.endContainer !== box && (!active.endContainer || !box.contains(active.endContainer))) {
         return 'DOT_INSERT_SELECTION_BLOCKED';
       }
     }
   }
   if ('anchorNode' in select &&
       select.anchorNode !== box && (!select.anchorNode || !box.contains(select.anchorNode))) {
     return 'DOT_INSERT_SELECTION_BLOCKED';
   }
   if ('focusNode' in select &&
       select.focusNode !== box && (!select.focusNode || !box.contains(select.focusNode))) {
     return 'DOT_INSERT_SELECTION_BLOCKED';
   }
 } catch (_err) {
   return 'DOT_INSERT_SELECTION_BLOCKED';
 }
 const preInsert = inspect(false, true);
 const preInsertStop = stopped('BEFORE_WRITE', preInsert);
 if (preInsertStop !== null) return preInsertStop;
 if (!sameComposerOwner(first, preInsert) || preInsert.box !== box ||
     document.activeElement !== box) {
   return 'DOT_INSERT_FOCUS_IDENTITY_BLOCKED';
 }
 if (typeof document.execCommand !== 'function') return 'DOT_INSERT_COMMAND_REJECTED';
 let cmdOk;
 try {
   cmdOk = document.execCommand('insertText', false, args.text);
 } catch (_err) {
   return 'DOT_INSERT_COMMAND_UNKNOWN';
 }
 if (cmdOk === false) {
   try {
     const postReject = inspect();
     if (typeof postReject === 'string' || matches(postReject.inventory).length ||
         !sameComposerOwner(first, postReject) || postReject.box !== box) {
       return 'DOT_INSERT_COMMAND_UNKNOWN';
     }
   } catch (_err) {
     return 'DOT_INSERT_COMMAND_UNKNOWN';
   }
   return 'DOT_INSERT_COMMAND_REJECTED';
 }
 if (cmdOk !== true) return 'DOT_INSERT_COMMAND_UNKNOWN';
 try {
   const postInsert = inspect(true);
   if (typeof postInsert === 'string' || matches(postInsert.inventory).length ||
       !sameComposerOwner(first, postInsert)) {
     return 'DOT_INSERT_READBACK_UNPROVEN';
   }
 } catch (_err) {
   return 'DOT_INSERT_READBACK_UNPROVEN';
 }
 return recovered ? 'DOT_INSERT_STAGED_EXACT_REFOCUSED' : 'DOT_INSERT_STAGED_EXACT';
"""


def _insert_body(*, dot: bool = False) -> str:
    if dot:
        return _dot_insert_body()
    refs_guard = "!refsOk()" if dot else "(args.project && !turnRefs())"
    return """
 const result = inspect();
 if (typeof result === 'string' || matches().length || """ + refs_guard + """) return false;
 const box=result.box;
 box.focus();
 if (document.activeElement !== box || box.textContent !== '') return false;
 if (args.documentClock && (inspect().box !== box || matches().length || """ + refs_guard + """)) return false;
 const select=window.getSelection(), range=document.createRange();
 if(!select) return false;
 range.selectNodeContents(box); range.collapse(true);
 select.removeAllRanges(); select.addRange(range);
 if(!document.execCommand('insertText',false,args.text)) return false;
 if(!equivalent(box, true)) return false;
 if (args.nativeProjectSend) return true;
 box.dispatchEvent(new InputEvent('input', {
   bubbles:true, composed:true, inputType:'insertText', data:args.text
 }));
 return equivalent(box, true);
"""


_INSERT_BODY = _insert_body()
_INSERT = "(args) => { " + _GUARD + _INSERT_BODY + "}"
_DOT_INSERT = "(args) => { " + _DOT_GUARD + _insert_body(dot=True) + "}"
_DOT_DRAFT_PRESENT = "(args) => { " + _DOT_GUARD + """
 if (!sameDocument() || !sameRoute()) return 'TARGET_PAGE_CHANGED';
 const hasText = el => visibleRendered(el) && (
   (typeof el.value === 'string' && el.value !== '') ||
   (el.textContent || '') !== ''
 );
 const thread = dotThread();
 const history = dotHistoryList(thread);
 const roots = [...document.querySelectorAll(DOT_ROOT_SEL)];
 // Never hide a draft inside contradictory composer/history ownership.
 const overlaps = history && roots.some(root => history.contains(root) || root.contains(history));
 const list = overlaps ? null : history;
 if (list && roots.some(root => {
       const region = dotComposerRegion(thread, list, root);
       return region && dotComposerMedia(region, list);
     })) return true;
 if (thread && [...thread.querySelectorAll(DOT_DRAFT_EDITOR_SEL)].some(
       el => !list?.contains(el) && dotDraftText(el) !== '')) return true;
 const hasAttachments = root =>
   [...root.querySelectorAll('input[type="file"], img, video, audio, object, embed, canvas, ' +
      DOT_DRAFT_CHIP_SEL)].some(el => dotDraftAttachment(el, list));
 const scopes = [...new Set([
   ...document.querySelectorAll(DOT_WRAP_SEL),
   ...document.querySelectorAll(DOT_ROOT_SEL),
   ...document.querySelectorAll(DOT_FOOTER_SEL),
   ...document.querySelectorAll(DOT_MARKDOWN_SEL),
 ])];
 for (const scope of scopes) {
   if ([...scope.querySelectorAll(
         'textarea, [contenteditable]:not([contenteditable="false"]), [role="textbox"]'
       )].some(hasText) || hasAttachments(scope)) {
     return true;
   }
 }
 if ([...document.querySelectorAll(
       'main textarea, main [contenteditable]:not([contenteditable="false"]), main [role="textbox"]'
     )].some(hasText)) {
   return true;
 }
 if ([...document.querySelectorAll('input[type="file"], ' + DOT_DRAFT_CHIP_SEL)].some(
       el => el.closest('main') && dotDraftAttachment(el, list))) return true;
 return false;
}"""
_DOT_CLEANUP_BLANK_SAFE = """(args) => {
 if (!args || typeof args.documentClock !== 'number' || !Number.isFinite(args.documentClock) ||
     args.documentClock <= 0) return false;
 return location.href === 'about:blank' &&
   performance.timeOrigin === args.documentClock &&
   history.length === 1 &&
   !window.opener &&
   document.readyState === 'complete' &&
   !!document.head && !document.head.childNodes.length &&
   !!document.body && !document.body.childNodes.length &&
   (document.body.textContent || '') === '';
}"""
_READY_BODY = """
 if (nativeProjectDraft) return typeof readyProjectSend() !== 'string';
 const result=inspect(true);
 if(typeof result === 'string' || matches().length) return false;
 return result.buttons.length === 1 && sendEnabled(result.buttons[0]);
"""
_READY = "(args) => { " + _GUARD + _READY_BODY + "}"
_DOT_READY = "(args) => { " + _DOT_GUARD + _READY_BODY + "}"
_PROJECT_NATIVE_READY_STATUS_BODY = """
 const result = readyProjectSend();
 return typeof result === 'string' ? result : 'READY';
"""
_PROJECT_NATIVE_READY_STATUS = "(args) => { " + _GUARD + _PROJECT_NATIVE_READY_STATUS_BODY + "}"
# Legacy callers keep the same status. Only the exact native timeout sample
# opts into detail from the existing staged-payload inspector.
_DOT_NATIVE_READY_STATUS = "(args) => { " + _DOT_GUARD + """
 const result = readyProjectSend();
 if (result === 'SURFACE_UNPROVEN' && args.nativeReadySurfaceDetails === true) {
   const reason = inspect(true, true);
   if (typeof reason === 'string' &&
       """ + json.dumps(sorted(_DOT_SURFACE_FAILURES)) + """.includes(reason))
     return 'DOT_SURFACE_' + reason;
   if (typeof reason !== 'string' && matches(reason.inventory).length)
     return 'OUTBOUND_ALREADY_PRESENT';
 }
 return typeof result === 'string' ? result : 'READY';
}"""
_CLICK_BODY = """
 const result=inspect(true);
 if(typeof result === 'string' || matches().length ||
    result.buttons.length !== 1) return false;
 const button=result.buttons[0];
 if(!sendEnabled(button)) return false;
 if (args.documentClock) {
   const refs = turnRefs();
   if (!refs || (args.standbyRefs &&
       (refs.length !== args.standbyRefs.length ||
        [...refs].sort().some((ref, index) => ref !== args.standbyRefs[index])))) return false;
   button.click();
   return refs;
 }
 button.click(); return true;
"""
_CLICK = "(args) => { " + _GUARD + _CLICK_BODY + "}"
_PROJECT_NATIVE_BUTTON_BODY = """
 const validatedSend = () => {
   const result = readyProjectSend();
   return typeof result === 'string' ? null : result;
 };
"""
_PROJECT_NATIVE_BUTTON = "(args) => { " + _GUARD + _PROJECT_NATIVE_BUTTON_BODY + "return validatedSend(); }"
_PROJECT_NATIVE_BUTTON_CURRENT = "(button, args) => { " + _GUARD + _PROJECT_NATIVE_BUTTON_BODY + """
 return validatedSend() === button;
}"""
_DOT_NATIVE_BUTTON = "(args) => { " + _DOT_GUARD + _PROJECT_NATIVE_BUTTON_BODY + "return validatedSend(); }"
_DOT_NATIVE_BUTTON_CURRENT = "(button, args) => { " + _DOT_GUARD + _PROJECT_NATIVE_BUTTON_BODY + """
 return validatedSend() === button;
}"""
_DOT_NATIVE_BUTTON_RELEASE_CURRENT = "(button, args) => { " + _DOT_GUARD + """
 if (!button || (button.isConnected === false) || !document.documentElement?.contains(button)) return null;
 const composer = inspectComposer(true);
 if (typeof composer === 'string') return null;
 if (composer.buttons.length !== 1 || composer.buttons[0] !== button) return null;
 if (sendBlock(button) !== null) return null;
 if (args.a03OwnerRoomMode === true) {
   if (args.account_id || document.querySelectorAll('[data-account-id]').length !== 0) return null;
   const ownerRef = args.ownerUserRef;
   if (typeof ownerRef !== 'string' || !DOT_PROJ_REF.test(ownerRef)) return null;
   const anchorOccurrences = [...document.querySelectorAll(
     '[data-message-id*="' + ownerRef + '"], [data-turn-id*="' + ownerRef + '"]'
   )];
   if (anchorOccurrences.length > DOT_MAX_TURN_NODES) return null;
   const candidateRows = anchorOccurrences.filter(el => el.matches('article.message-row.self'));
   if (candidateRows.length !== 1) return null;
   const anchor = dotCanonicalRow(candidateRows[0], composer.list, true);
   if (!anchor || !anchor.isOwner || anchor.ref !== ownerRef) return null;
   if (!visibleRendered(anchor.row) || !visibleRendered(anchor.textEl)) return null;
   const validatedHosts = new Map();
   for (const el of anchorOccurrences) {
     if (el === anchor.row || el === anchor.body) continue;
     if (isOwnedHistoryImageControl(el, anchor)) continue;
     if (el.getAttribute('data-message-id') === anchor.fullId) {
       const hostRow = el.closest('article.message-row');
       if (hostRow && hostRow !== anchor.row) {
         if (!validatedHosts.has(hostRow)) {
           validatedHosts.set(hostRow, dotCanonicalRow(hostRow, composer.list, true));
         }
         const host = validatedHosts.get(hostRow);
         if (host && host.ref !== anchor.ref && isCanonicalReplyNavigation(el, host)) continue;
       }
     }
     return null;
   }
   const anchorText = dotContainerText(anchor.textEl);
   if (typeof anchorText !== 'string' || !anchorText.length || anchorText.length > 8192) return null;
   return {ok: true, anchorText};
 }
 return {ok: true};
}"""
_PROJECT_AGY_ACTION = "(args) => { " + _GUARD + """
 if (!Number.isSafeInteger(args.expires_ms) || Date.now() >= args.expires_ms ||
     !args.project || !args.documentClock) return false;
 if (args.action === 'stage' && turnRefs()) {
""" + _INSERT_BODY + """
 }
 if (args.action === 'send') {
""" + _CLICK_BODY + """
 }
 return false;
}"""
_PROVE = "(args) => { " + _GUARD + """
 if (!sameDocument() || !sameRoute() || !accountMatches() || surfaceBlocked()) return false;
 const found=matches();
 if (args.documentClock) {
   if (found.length !== 1 || !visible('main [data-message-author-role="user"]').includes(found[0]))
     return false;
   const node = found[0].closest('[data-message-id], [data-turn-id]');
   if (!node || found[0].closest('form,[contenteditable="true"],[data-message-author-role="assistant"]'))
     return false;
   const ref = node.getAttribute('data-message-id') || node.getAttribute('data-turn-id');
   if (!ref || !/^[0-9a-zA-Z._-]{1,64}$/.test(ref) || args.priorRefs.includes(ref)) return false;
   const owners = [...document.querySelectorAll('[data-message-id], [data-turn-id]')].filter(
     el => el.getAttribute('data-message-id') === ref || el.getAttribute('data-turn-id') === ref);
   return owners.length === 1 ? ref : false;
 }
 return found.length===1 && found[0].getClientRects().length > 0;
}"""
_DOT_PROVE = "(args) => { " + _DOT_GUARD + " return dotProve(); }"

_DOT_ASSISTANT_RESEARCH = "(args) => { " + _DOT_GUARD + r"""
 const DOT_SEND_ERROR_SEL = '[data-testid*="send-error" i], [data-testid="retry-send-button"]';
 const DOT_ERROR_SEL = DOT_SEND_ERROR_SEL + ', [data-testid*="stream-error" i], ' +
   '[data-testid*="response-error" i], [data-testid="conversation-turn-error"], [data-testid="retry-button"], ' +
   '[data-testid="retry-response-button"], [data-state="error"], [data-state="cancelled"], ' +
   '[data-status="error"], [data-status="failed"], [data-status="cancelled"], ' +
   '[data-message-status="error"], [data-dot-message-status="error"], ' +
   '[data-dot-message-status="failed"], [data-dot-message-status="cancelled"], [data-error="true"]';
 const DOT_STREAM_SEL = '[aria-busy="true"], [role="progressbar"], [data-is-thinking="true"], ' +
   '[data-is-streaming="true"], [data-streaming="true"], [data-state="thinking"], [data-state="running"], ' +
   '[data-state="streaming"], [data-state="pending"], [data-state="in_progress"], ' +
   '[data-status="pending"], [data-status="streaming"], [data-status="sending"], ' +
   '[data-message-status="streaming"], [data-message-status="in_progress"], [data-message-status="pending"], ' +
   '[data-dot-message-status="streaming"], [data-dot-message-status="in_progress"], ' +
   '[data-dot-message-status="pending"], [data-final="false"], [data-complete="false"], ' +
   '.result-streaming, [data-testid*="thinking" i], [data-testid*="tool-call" i], ' +
   '[data-testid*="streaming" i], [data-testid*="typing" i]';
 const DOT_REPLY_ATTRS = [
   'data-reply-to-message-id', 'data-reply-to-id', 'data-parent-message-id',
   'data-in-reply-to', 'data-reply-target-id', 'data-quoted-message-id',
 ];
 const DOT_STATUS_ATTRS = ['data-state', 'data-status', 'data-message-status', 'data-dot-message-status'];
 const DOT_FINAL_OK_STATES = new Set([
   'complete', 'completed', 'finished', 'final', 'done', 'sent', 'delivered', 'finished_successfully',
 ]);
 const DOT_EXCLUDED_ANCESTORS = 'form, textarea, input, [contenteditable], [role="textbox"], nav, header, button, [role="toolbar"]';

 if (!sameDocument() || !sameRoute()) return {status: 'TARGET_PAGE_CHANGED'};
 if (!projectMatches()) return {status: 'SURFACE_UNPROVEN'};
 if (!accountMatches()) return {status: 'ACCOUNT_UNPROVEN'};
 if (authBlocked()) return {status: 'PROJECT_AUTH_SURFACE'};
 if (dotSurfaceBlocked(true)) return {status: 'SURFACE_UNPROVEN'};
 if (document.querySelectorAll('*').length > 20000) return {status: 'SURFACE_UNPROVEN'};
 if (!Array.isArray(args.priorRefs) || args.priorRefs.length > DOT_MAX_ROWS ||
     new Set(args.priorRefs).size !== args.priorRefs.length ||
     args.priorRefs.some(ref => typeof ref !== 'string' || !DOT_PROJ_REF.test(ref))) {
   return {status: 'SURFACE_UNPROVEN'};
 }
 if (typeof args.expectedRequestSha256 !== 'string' || !/^[0-9a-f]{64}$/.test(args.expectedRequestSha256) ||
     typeof args.expectedReservationId !== 'string' || !/^[0-9a-f]{64}$/.test(args.expectedReservationId)) {
   return {status: 'SURFACE_UNPROVEN'};
 }

 const thread = dotThread();
 if (!thread) return {status: 'SURFACE_UNPROVEN'};
 const inv = dotInventory(thread);
 if (!inv.ok) return {status: inv.ambiguous ? 'AMBIGUOUS_USER_TURN' : 'SURFACE_UNPROVEN'};

 let userRow = null;
 const expectedUserRef = typeof args.expectedUserRef === 'string' && args.expectedUserRef.length ? args.expectedUserRef : null;
 if (expectedUserRef !== null) {
   if (!DOT_PROJ_REF.test(expectedUserRef) || args.priorRefs.includes(expectedUserRef)) {
     return {status: 'SURFACE_UNPROVEN'};
   }
   const byRef = inv.rows.filter(r => r.ref === expectedUserRef);
   if (args.trainingReturn === true && byRef.length === 0) {
     // The already captured turn can be outside the currently mounted history.
     // Never substitute a different USER turn, even if it contains the same text.
     const copied = inv.rows.some(r => r.isOwner && dotMessageMatches(r.textEl));
     return {status: copied ? 'AMBIGUOUS_USER_TURN' : 'PINNED_USER_NOT_MOUNTED'};
   }
   if (byRef.length !== 1) return {status: 'NO_USER_TURN'};
   if (!byRef[0].isOwner || !dotMessageMatches(byRef[0].textEl)) return {status: 'NO_USER_TURN'};
   const matchedOwners = inv.rows.filter(r => r.isOwner && dotMessageMatches(r.textEl));
   if (matchedOwners.length !== 1 || matchedOwners[0] !== byRef[0]) return {status: 'AMBIGUOUS_USER_TURN'};
   userRow = byRef[0];
 } else {
   const matched = inv.rows.filter(r => r.isOwner && dotMessageMatches(r.textEl));
   if (matched.length > 1) return {status: 'AMBIGUOUS_USER_TURN'};
   if (matched.length !== 1) {
     return {status: 'NO_USER_TURN'};
   }
   userRow = matched[0];
   if (!DOT_PROJ_REF.test(userRow.ref) || /^localui-[0-9a-f]{56}$/.test(userRow.ref) ||
       args.priorRefs.includes(userRow.ref)) {
     return {status: 'NO_USER_TURN'};
   }
 }
 const userIdx = inv.rows.indexOf(userRow);
 if (userIdx < 0) return {status: 'NO_USER_TURN'};

 const afterRows = inv.rows.slice(userIdx + 1);
 if (afterRows.some(r => args.priorRefs.includes(r.ref))) {
   return {status: 'HISTORY_REORDERED', userRef: userRow.ref};
 }

 const shows = (root, selector) =>
   (root.matches(selector) && visibleRendered(root)) ||
   [...root.querySelectorAll(selector)].some(visibleRendered);

 const sendFailed = [...thread.querySelectorAll(DOT_SEND_ERROR_SEL)].some(el =>
   visibleRendered(el) && !el.closest('nav, header, aside'));
 if (sendFailed) return {status: 'RESPONSE_ERROR', userRef: userRow.ref};

 const activeStop = [...thread.querySelectorAll(args.stop + ', ' + DOT_EXTRA_STOP_SEL)].some(el =>
   visibleRendered(el) && !el.closest('nav, header, aside') &&
   !el.disabled && el.getAttribute('aria-disabled') !== 'true');
 if (activeStop) return {status: 'STREAMING', userRef: userRow.ref};

 const threadStreaming = [...inv.list.querySelectorAll(DOT_STREAM_SEL)].some(el =>
   visibleRendered(el) && !el.closest('article.message-row'));
 if (threadStreaming) return {status: 'STREAMING', userRef: userRow.ref};

 const extractReplyAssociation = row => {
   const nodes = [row, ...row.querySelectorAll('*')];
   let found = false;
   let targetRef = null;
   let targetFullId = null;
   for (const node of nodes) {
     for (const attr of DOT_REPLY_ATTRS) {
       const val = node.getAttribute(attr);
       if (val === null) continue;
       found = true;
       const trimmed = val.trim();
       const m = DOT_FULL_ID.exec(trimmed);
       let ref = null;
       let fullId = null;
       if (m) {
         ref = m[1];
         fullId = trimmed;
       } else if (DOT_PROJ_REF.test(trimmed)) {
         ref = trimmed;
       } else {
         return {present: true, valid: false, matchesUser: false, ref: null};
       }
       if (targetRef !== null && targetRef !== ref) {
         return {present: true, valid: false, matchesUser: false, ref: null};
       }
       if (targetFullId !== null && fullId !== null && targetFullId !== fullId) {
         return {present: true, valid: false, matchesUser: false, ref: null};
       }
       targetRef = ref;
       if (fullId !== null) targetFullId = fullId;
     }
   }
   if (!found) return {present: false, valid: true, matchesUser: false, ref: null};
   const matchesUser = targetRef === userRow.ref && (targetFullId === null || targetFullId === userRow.fullId);
   return {present: true, valid: true, matchesUser, ref: targetRef};
 };

 const mentionsExpectedIds = rowObj => {
   const raw = rowObj.body.textContent || '';
   return raw.includes(args.expectedReservationId) || raw.includes(args.expectedRequestSha256);
 };

 const nativeDotJsonHeader = (block, codeEl) => {
   if (block.tagName !== 'DIV' || block.children.length !== 2 ||
       !visibleRendered(block) ||
       [...block.childNodes].some(n => n.nodeType !== 1 &&
         (n.nodeType !== 3 || n.textContent.trim() !== ''))) return null;
   const [header, codeBox] = block.children;
   if (header.tagName !== 'DIV' || header.getAttribute('data-markdown-copy') !== 'exclude' ||
       !visibleRendered(header) || header.textContent.trim().toLowerCase() !== 'json' ||
       header.querySelector('pre,code,a,input,textarea,[contenteditable],iframe,img,video,audio,object,embed') ||
       codeBox.tagName !== 'DIV' || codeEl.parentElement !== codeBox ||
       codeBox.children.length !== 1) return null;
   return header;
 };

 const hasUncertainStatus = row => {
   const nodes = [row, ...row.querySelectorAll('*')];
   const nativeBlocks = [...row.querySelectorAll('.message-body [data-markdown-copy="code-block"]')];
   const codes = nativeBlocks.length === 1 ? [...nativeBlocks[0].querySelectorAll('code')] : [];
   const chrome = codes.length === 1 ? nativeDotJsonHeader(nativeBlocks[0], codes[0]) : null;
   const isToolbarState = node => chrome && chrome.contains(node) &&
     node.matches('button[type="button"][aria-label]') &&
     ['open', 'closed'].includes(node.getAttribute('data-state'));
   for (const node of nodes) {
     if (node !== row && !visibleRendered(node)) continue;
     for (const flag of ['data-final', 'data-complete']) {
       const val = node.getAttribute(flag);
       if (val !== null && val.trim().toLowerCase() !== 'true') return true;
     }
     for (const attr of DOT_STATUS_ATTRS) {
       const val = node.getAttribute(attr);
       if (attr === 'data-state' && isToolbarState(node)) continue;
       if (val !== null && !DOT_FINAL_OK_STATES.has(val.trim().toLowerCase())) return true;
     }
   }
   return false;
 };

 const codeTextStrict = (node, depth = 0) => {
   if (depth > 16) return null;
   if (node.nodeType === 3) return node.textContent;
   if (node.nodeType !== 1) return null;
   if (node.tagName === 'BR') return node.childNodes.length === 0 && renderedEl(node) ? '\n' : null;
   if (!visibleRendered(node)) return null;
   if (node.tagName === 'BUTTON' || node.closest('button')) return null;
   let out = '';
   for (const child of node.childNodes) {
     const part = codeTextStrict(child, depth + 1);
     if (part === null) return null;
     out += part;
   }
   return out;
 };

 const nonPreTextAllowed = (root, pre, dotHeader = null) => {
   const walk = (node, depth = 0) => {
     if (depth > 16) return false;
     if (node === pre || node === dotHeader) return true;
     if (node.nodeType === 3) {
       const trimmed = (node.textContent || '').trim();
       if (!trimmed) return true;
       const parent = node.parentElement;
       if (!parent || !visibleRendered(parent)) return false;
       if (parent.closest('button')) return true;
       const header = parent.closest('[data-code-header], [data-code-language], [role="toolbar"], .code-header, .code-block-header');
       if (header && root.contains(header) && /^(?:json|copy(?:\s+code)?|copied)$/i.test(trimmed)) return true;
       return false;
     }
     if (node.nodeType !== 1) return false;
     if (!visibleRendered(node)) {
       return (node.textContent || '').trim() === '';
     }
     for (const child of node.childNodes) {
       if (!walk(child, depth + 1)) return false;
     }
     return true;
   };
   return walk(root, 0);
 };

 const codeLangOk = el => {
   const dataLang = el.getAttribute('data-language');
   if (dataLang !== null && dataLang.trim() !== '' && dataLang.trim().toLowerCase() !== 'json') return false;
   const cls = el.getAttribute('class') || '';
   for (const token of cls.split(/\s+/)) {
     const m = /^(?:language|lang)-([A-Za-z0-9_+-]+)$/i.exec(token);
     if (m && m[1].toLowerCase() !== 'json') return false;
   }
   return true;
 };

 const maxChars = Number.isSafeInteger(args.assistantMaxChars) && args.assistantMaxChars > 0
   ? args.assistantMaxChars : 32768;

 const extractAssistantPayload = rowObj => {
   if (!visibleRendered(rowObj.row) || !visibleRendered(rowObj.body)) return {kind: 'INVALID'};
   const selBody = [...rowObj.body.querySelectorAll('.message-text[data-dot-selectable-message="true"]')];
   const selRow = [...rowObj.row.querySelectorAll('.message-text[data-dot-selectable-message="true"]')];
   if (selBody.length > 1 || selRow.length !== selBody.length) return {kind: 'INVALID'};
   let textEl = null;
   if (selBody.length === 1) {
     textEl = selBody[0];
   } else {
     const plainBody = [...rowObj.body.querySelectorAll('.message-text')];
     const plainRow = [...rowObj.row.querySelectorAll('.message-text')];
     if (plainBody.length !== 1 || plainRow.length !== 1 || plainBody[0] !== plainRow[0]) {
       return {kind: 'INVALID'};
     }
     textEl = plainBody[0];
   }
   if (!visibleRendered(textEl) || rowObj.row.closest(DOT_EXCLUDED_ANCESTORS) ||
       textEl.closest(DOT_EXCLUDED_ANCESTORS)) {
     return {kind: 'INVALID'};
   }
   if ([...textEl.querySelectorAll('*')].some(el => (el.textContent || '').trim() !== '' && !visibleRendered(el))) {
     return {kind: 'INVALID'};
   }
   const renderedBlocks = [...textEl.querySelectorAll('[data-markdown-copy="code-block"]')];
   if (renderedBlocks.length > 1) return {kind: 'INVALID'};
   const pres = [...textEl.querySelectorAll('pre')];
   if (pres.length > 1) return {kind: 'INVALID'};
   let extracted = null;
   if (pres.length === 1) {
     const pre = pres[0];
     if (!visibleRendered(pre) || !codeLangOk(pre)) return {kind: 'INVALID'};
     const preCodes = [...pre.querySelectorAll('code')];
     const allCodes = [...textEl.querySelectorAll('code')];
     if (preCodes.length > 1 || allCodes.length !== preCodes.length) return {kind: 'INVALID'};
     const codeRoot = preCodes.length === 1 ? preCodes[0] : pre;
     if (!visibleRendered(codeRoot) || !codeLangOk(codeRoot)) return {kind: 'INVALID'};
     if (!nonPreTextAllowed(textEl, pre)) return {kind: 'INVALID'};
     const rawCode = codeTextStrict(codeRoot);
     if (typeof rawCode !== 'string') return {kind: 'INVALID'};
     extracted = args.a03BrainReturn === true ? rawCode : rawCode.replace(/\r\n/g, '\n').trim();
   } else {
     const codes = [...textEl.querySelectorAll('code')];
     if (codes.length > 1) return {kind: 'INVALID'};
     if (codes.length === 1) {
       const codeEl = codes[0];
       let dotHeader = null;
       if (renderedBlocks.length === 1) {
         // Native Dot renders its fenced JSON without PRE; the first sibling is
         // chrome (JSON label + copy controls), not a second message payload.
         dotHeader = nativeDotJsonHeader(renderedBlocks[0], codeEl);
         if (!dotHeader) return {kind: 'INVALID'};
       }
       if (!visibleRendered(codeEl) || !codeLangOk(codeEl) || !nonPreTextAllowed(textEl, codeEl, dotHeader)) {
         return {kind: 'INVALID'};
       }
       const rawCode = codeTextStrict(codeEl);
       if (typeof rawCode !== 'string') return {kind: 'INVALID'};
       extracted = args.a03BrainReturn === true ? rawCode : rawCode.replace(/\r\n/g, '\n').trim();
     } else {
       const rawPlain = dotContainerText(textEl);
       if (typeof rawPlain !== 'string') return {kind: 'INVALID'};
       if (args.a03BrainReturn === true) {
         const exactFence = /^```json\r?\n([\s\S]+?)\r?\n```$/.exec(rawPlain.trim());
         if (!exactFence || exactFence[1].includes('```')) return {kind: 'INVALID'};
         extracted = exactFence[1];
       } else {
       let candidateText = rawPlain.replace(/\r\n/g, '\n').trim();
       const fenced = /^```(?:json)?\n([\s\S]+?)\n```$/.exec(candidateText);
       if (fenced) {
         if (fenced[1].includes('```')) return {kind: 'INVALID'};
         candidateText = fenced[1].trim();
       }
       extracted = candidateText;
       }
     }
   }
   if (!extracted) return {kind: 'EMPTY'};
   if (extracted.length > maxChars) return {kind: 'TOO_LARGE'};
   if (!extracted.trim().startsWith('{') || !extracted.trim().endsWith('}')) return {kind: 'INVALID'};
   return {kind: 'OK', text: extracted};
 };

 let firstInterveningUserPos = afterRows.length;
 const directToUser = [];
 const directToOther = [];
 const unlinked = [];
 const unverifiedNonSelf = [];

 for (let pos = 0; pos < afterRows.length; pos++) {
   const entry = afterRows[pos];
   if (entry.isOwner) {
     if (pos < firstInterveningUserPos) firstInterveningUserPos = pos;
     continue;
   }
   const replyInfo = extractReplyAssociation(entry.row);
   const isMarkD = entry.author.dotMsg &&
     !entry.author.selfAncestor &&
     !entry.author.userEvidence &&
     !entry.author.otherNonUserRole &&
     !entry.author.unknownAuthor;
   if (!isMarkD) {
     unverifiedNonSelf.push({entry, pos, replyInfo});
     continue;
   }
   if (replyInfo.present && !replyInfo.valid) {
     return {status: 'REPLY_UNBOUND', userRef: userRow.ref};
   }
   if (replyInfo.present && replyInfo.matchesUser) {
     directToUser.push({entry, pos, replyInfo});
   } else if (replyInfo.present) {
     directToOther.push({entry, pos, replyInfo});
   } else {
     unlinked.push({entry, pos, replyInfo});
   }
 }

 for (const item of unverifiedNonSelf) {
   if ((item.replyInfo.present && item.replyInfo.matchesUser) || mentionsExpectedIds(item.entry)) {
     return {status: 'AUTHOR_UNVERIFIED', userRef: userRow.ref};
   }
 }

 let selected = null;
 let isDirectReply = false;
 if (directToUser.length > 1) {
   return {status: 'AMBIGUOUS_ASSISTANT_TURN', userRef: userRow.ref};
 }
 if (directToUser.length === 1) {
   if (directToOther.some(item => mentionsExpectedIds(item.entry)) ||
       unlinked.some(item => mentionsExpectedIds(item.entry))) {
     return {status: 'AMBIGUOUS_ASSISTANT_TURN', userRef: userRow.ref};
   }
   selected = directToUser[0].entry;
   isDirectReply = true;
 } else {
   if (directToOther.some(item => mentionsExpectedIds(item.entry))) {
     return {status: 'REPLY_UNBOUND', userRef: userRow.ref};
   }
   const unlinkedBeforeUser = unlinked.filter(item => item.pos < firstInterveningUserPos);
   const unlinkedAfterUser = unlinked.filter(item => item.pos > firstInterveningUserPos);
   if (unlinkedAfterUser.some(item => mentionsExpectedIds(item.entry))) {
     return {
       status: unlinkedBeforeUser.length === 0 ? 'INTERVENING_USER_TURN' : 'AMBIGUOUS_ASSISTANT_TURN',
       userRef: userRow.ref,
     };
   }
   if (unlinkedBeforeUser.length === 0) {
     if (unverifiedNonSelf.some(item => item.pos < firstInterveningUserPos)) {
       return {status: 'AUTHOR_UNVERIFIED', userRef: userRow.ref};
     }
     return {status: 'NO_ASSISTANT_TURN', userRef: userRow.ref};
   }
   if (unlinkedBeforeUser.length > 1) {
     return {status: 'AMBIGUOUS_ASSISTANT_TURN', userRef: userRow.ref};
   }
   selected = unlinkedBeforeUser[0].entry;
   isDirectReply = false;
 }

 if (!visibleRendered(selected.row) || !visibleRendered(selected.body)) {
   return {status: 'RESPONSE_INVALID', userRef: userRow.ref};
 }
 if (shows(selected.row, DOT_ERROR_SEL)) {
   return {status: 'RESPONSE_ERROR', userRef: userRow.ref};
 }
 if (shows(selected.row, DOT_STREAM_SEL)) {
   return {status: 'STREAMING', userRef: userRow.ref};
 }
 if (hasUncertainStatus(selected.row)) {
   return {status: 'FINALITY_UNVERIFIED', userRef: userRow.ref};
 }
 const payload = extractAssistantPayload(selected);
 if (payload.kind === 'TOO_LARGE') return {status: 'RESPONSE_TOO_LARGE', userRef: userRow.ref};
 if (payload.kind === 'EMPTY') return {status: 'NO_ASSISTANT_TURN', userRef: userRow.ref};
 if (payload.kind !== 'OK') return {status: 'RESPONSE_INVALID', userRef: userRow.ref};
 return {
   status: 'COMPLETE',
   userRef: userRow.ref,
   assistantRef: selected.ref,
   directReply: isDirectReply,
   replyToRef: isDirectReply ? userRow.ref : null,
   authorEvidence: 'DOT_MESSAGE_MARKED',
   text: payload.text,
 };
}"""

_PRE_STAGE_REFS_BODY = """
 return sameDocument() && sameRoute() && projectMatches() && accountMatches() && turnRefs();
"""
_PRE_STAGE_REFS = "(args) => { " + _GUARD + _PRE_STAGE_REFS_BODY + "}"
_DOT_PRE_STAGE_REFS = "(args) => { " + _DOT_GUARD + _PRE_STAGE_REFS_BODY + "}"
_PROJECT_RECOVERY_PROBE = "(args) => { " + _GUARD + """
 if (args.recoveryMode === 'blank') {
   if (!sameDocument() || location.href !== 'about:blank') return 'TARGET_PAGE_CHANGED';
   if (history.length !== 1 || window.opener || document.readyState !== 'complete' ||
       !document.head || document.head.childNodes.length ||
       !document.body || document.body.childNodes.length ||
       (document.body.textContent || '') !== '' ||
       document.querySelectorAll('*').length > 20000) return 'UNRECOVERABLE';
   return 'RECOVERABLE_BLANK';
 }
 if (args.recoveryMode !== 'project') return 'UNRECOVERABLE';
 if (!sameDocument() || !sameRoute()) return 'TARGET_PAGE_CHANGED';
 if (!projectMatches()) return 'UNRECOVERABLE';
 if (!accountMatches()) return 'ACCOUNT_UNPROVEN';
 if (args.directProject && authBlocked()) return 'PROJECT_AUTH_SURFACE';
 if (!args.directProject && authBlocked()) return 'UNRECOVERABLE';
 if (document.querySelectorAll('*').length > 20000) return 'UNRECOVERABLE';
 if (visible(args.stop).length || document.querySelectorAll(args.stop).length) return 'GENERATION_ACTIVE';
 const editableDrafts = [
   ...document.querySelectorAll(composerSel),
   ...document.querySelectorAll('[contenteditable="true"], [contenteditable=""], [contenteditable="plaintext-only"], textarea'),
 ];
 if (editableDrafts.some(el => (el.textContent || '') !== '' ||
     (typeof el.value === 'string' && el.value !== ''))) return 'DRAFT_PRESENT';
 if ([...document.querySelectorAll('input[type="file"]')].some(
     input => input.files && input.files.length)) return 'DRAFT_PRESENT';
 if (document.querySelectorAll(
     'form img, form video, form audio, form object, form embed, form canvas').length) return 'DRAFT_PRESENT';
 const formNodes = new Set([...document.querySelectorAll('form')]);
 for (const el of editableDrafts) {
   for (let p = el.parentElement; p; p = p.parentElement) if (p.tagName === 'FORM') formNodes.add(p);
 }
 for (const form of formNodes) {
   if ([...form.querySelectorAll('input[type="file"]')].some(
       input => input.files && input.files.length)) return 'DRAFT_PRESENT';
   if ([...form.querySelectorAll(sendSel)].some(
       b => !b.disabled && b.getAttribute('aria-disabled') !== 'true')) return 'DRAFT_PRESENT';
 }
 if (turnNodes().length ||
     document.querySelector('main [data-message-author-role], main [data-user-message-bubble]') ||
     document.querySelector('[data-message-author-role], [data-user-message-bubble]') ||
     matches().length) return 'UNRECOVERABLE';
 const modalBlocked = visible(
   'dialog[open], [role="dialog"], [role="alertdialog"], [aria-modal="true"], [role="alert"], iframe'
 ).some(el => {
   const rect = el.getBoundingClientRect();
   return rect.width > 1 && rect.height > 1 && opaqueEnough(el);
 });
 if (modalBlocked) return 'UNRECOVERABLE';
 const mains = visible('main');
 if (mains.length > 1) return 'UNRECOVERABLE';
 const boxes = visible(composerSel);
 if (boxes.length > 1) return 'UNRECOVERABLE';
 const composerReady = (() => {
   if (boxes.length !== 1 || boxes[0].getAttribute('aria-disabled') === 'true' ||
       !editableComposer(boxes[0])) return false;
   const forms = [];
   for (let p = boxes[0].parentElement; p; p = p.parentElement) if (p.tagName === 'FORM') forms.push(p);
   return forms.length === 1;
 })();
 const notComplete = document.readyState !== 'complete';
 const loadingProgress = mains.length === 1
   ? visible('main[aria-busy="true"], main [role="progressbar"]').length > 0
   : visible('[aria-busy="true"], [role="progressbar"]').length > 0;
 if (notComplete || (loadingProgress && !composerReady)) return 'RECOVERABLE_LOADING';
 return 'UNRECOVERABLE';
}"""
_AGY_SURFACE_READY = "(args) => { " + _GUARD + """
 return document.readyState === 'complete' && document.querySelectorAll('*').length <= 20000 &&
   typeof inspect() !== 'string' && !matches().length;
}"""
_EXISTING_USER_TURN = "(args) => { " + _GUARD + _PROJECT_BUBBLE_CANDIDATES + """
 const readbackOnly = args.reservedNewChat === true && args.project && args.directProject;
 const pinnedReadback = readbackOnly && args.pinnedNativeReadback === true;
 if (!args.documentClock || document.readyState !== 'complete' ||
     document.querySelectorAll('*').length > 20000 ||
     (!pinnedReadback && args.reservedNewChat && (!args.directProject || !args.project || !directProjectChat())) ||
     (args.project ? (!sameDocument() || (pinnedReadback ? location.origin !== 'https://chatgpt.com' :
       !sameRoute() || !projectMatches()) || !accountMatches() ||
       surfaceBlocked(readbackOnly) ||
       !args.reservedNewChat && ![...document.querySelectorAll('nav a[href], aside a[href]')].some(
         a => a.href === args.url || a.href === args.canonicalChatUrl)) :
       typeof inspect() === 'string') || visible(verificationAndActivity(readbackOnly)).length) return false;
 const role = '[data-message-author-role]';
 const user = '[data-message-author-role="user"]';
 const nodes = document.querySelectorAll(`main ${role}, main [data-user-message-bubble]`);
 if (nodes.length > 4096) return false;
 const found = [...nodes].filter(el => {
   if (args.reservedNewChat) {
     // The semantic wrapper and its USER bubble describe the same turn.
     if (!el.matches('[data-user-message-bubble]') && el.matches(user) &&
         el.querySelector('[data-user-message-bubble]')) return false;
     return competingText(el);
   }
   if (el.matches('[data-user-message-bubble]') && !el.matches(role) && el.closest(user)) return false;
   // Collapsed lines are a competing candidate, never sufficient proof.
   return competingText(el);
 });
 if (found.length !== 1) return args.project && found.length > 1 ? 'AMBIGUOUS PROJECT TURN' : false;
 const turn = found[0];
 const bubble = args.reservedNewChat && turn.matches('[data-user-message-bubble]');
 const semanticTurn = turn.closest(role);
 if ((!bubble && !turn.matches(user)) || (semanticTurn && !semanticTurn.matches(user)) ||
     semanticTurn?.parentElement?.closest(role) ||
     turn.querySelector(role) || !turn.getClientRects().length ||
     turn.closest(
       'form, textarea, input, [contenteditable], [role="textbox"], nav, header, button, ' +
       '[role="toolbar"], [inert], [hidden], [aria-hidden="true"]')) return false;
 const rendered = el => {
   const style = getComputedStyle(el);
   return style.visibility === 'visible' && style.display !== 'none' &&
     style.opacity !== '0' && style.contentVisibility !== 'hidden';
 };
 for (let el = turn; el; el = el.parentElement) if (!rendered(el)) return false;
 if ([...turn.querySelectorAll('*')].some(el => el.textContent.trim() && (!rendered(el) ||
    el.matches('[hidden], [inert], [aria-hidden="true"]')))) return false;
 // Require the visible whole text too, even when raw text matched above.
 if (!equivalent(turn)) return false;
 const owner = turn.closest('[data-message-id], [data-turn-id]');
 if (!owner) return bubble ? 'EXACT PROJECT BUBBLE WITHOUT REF' : false;
 if (!owner.closest('main') || [...owner.querySelectorAll(role)].some(el => el !== (bubble ? semanticTurn : turn)) ||
     (bubble && owner.matches(role) && owner !== semanticTurn))
   return false;
 const ids = ['data-message-id', 'data-turn-id'];
 const refs = ids.map(attr => owner.getAttribute(attr)).filter(ref => ref !== null);
 if (!refs.length || refs.some(ref => !/^[0-9a-zA-Z._-]{1,64}$/.test(ref) ||
     args.priorRefs.includes(ref) || (args.reservedNewChat && /^localui-[0-9a-f]{56}$/.test(ref)))) return false;
 const owners = turnNodes();
 if (owners.length > 4096 || [...owners].some(el => el !== owner &&
     ids.some(attr => refs.includes(el.getAttribute(attr))))) return args.project ? 'AMBIGUOUS PROJECT TURN' : false;
 return refs[0];
}"""

_PROJECT_COMPETING_TURN = "(args) => { " + _GUARD + _PROJECT_BUBBLE_CANDIDATES + """
 const readbackOnly = args.reservedNewChat === true && args.project && args.directProject;
 return (args.projectHome && (!sameDocument() || !sameRoute() || surfaceBlocked(readbackOnly) ||
   (!args.reservedNewChat && !projectMatches()))) ||
   document.readyState !== 'complete' || document.querySelectorAll('*').length > 20000 ||
   matches().length > 0 || [...document.querySelectorAll('main [data-message-author-role="user"]')].some(
     turn => turn.textContent.replace(/\\r\\n/g,'\\n') === collapsedText) ||
   (args.reservedNewChat === true && [...document.querySelectorAll(projectBubbles)].some(competingText));
}"""

_PROJECT_DRAFT_DOM = r"""
 const find = (selector, root = document) => [...root.querySelectorAll(selector)];
 const visible = el => {
   if (!el.getClientRects().length || el.closest('[hidden], [aria-hidden="true"], [inert]')) return false;
   for (let node = el; node; node = node.parentElement) {
     const style = getComputedStyle(node);
     if (style.visibility !== 'visible' || style.opacity === '0' || style.contentVisibility === 'hidden')
       return false;
   }
   return true;
 };
"""

_PROJECT_HAS_DRAFT = r"""
 const hasDraft = () => {
   const composers = find(args.composer);
   const forms = new Set(composers.map(el => el.closest('form')).filter(Boolean));
   const hasText = el => visible(el) && (el.value ?? el.innerText ?? '').trim();
   // If the known composer disappears after navigation, retain the conservative
   // draft check rather than treating an unknown editor as an empty draft.
   if (!forms.size) return composers.some(hasText) ||
     find('main textarea, main [contenteditable]:not([contenteditable="false"]), main [role="textbox"]').some(hasText) ||
     find('form input[type="file"]').some(el => el.files?.length) ||
     find('form :is([data-testid*="attachment-chip" i], [data-testid*="file-preview" i], ' +
          '[data-testid*="file-chip" i])').some(visible);
   return composers.some(hasText) || [...forms].some(form =>
     find('textarea, [contenteditable]:not([contenteditable="false"]), [role="textbox"]', form).some(hasText) ||
     find('input[type="file"]', form).some(el => el.files?.length) ||
     find(':is([data-testid*="attachment-chip" i], [data-testid*="file-preview" i], ' +
          '[data-testid*="file-chip" i])', form).some(visible) ||
     find('img, video, audio, canvas, object, embed', form).some(visible));
 };
"""

_PROJECT_DRAFT_PRESENT = "(args) => { " + _PROJECT_DRAFT_DOM + _PROJECT_HAS_DRAFT + "return hasDraft(); }"

_PULSE_DECISIONS = frozenset({"APPROVE_DIRECTIVE", "REVISE", "HOLD", "STOP"})
_PULSE_RESPONSE_MAX_BYTES = 8192
_PULSE_RATIONALE_MAX_CHARS = 4096
_A10_RESEARCH_RESPONSE_MAX_BYTES = 32768
_A10_RESEARCH_RESPONSE_MAX_CHARS = 32768
_ASSISTANT_OBSERVATION_TOKEN = object()
_TRAINING_DOT_HEADER = "[AI COMMERCE TRAINING OUTCOME REQUEST]\n"
_TRAINING_DOT_MAX = 4096
_TRAINING_DOT_V2_MAX = 16 * 1024
_TRAINING_DOT_V2_ARM_MAX = 4096
_TRAINING_DOT_DIGEST = re.compile(r"[0-9a-f]{64}")
_ISSUED_TRAINING_DOT_WITNESSES = WeakValueDictionary()
_ISSUED_A03_BRAIN_DOT_OBSERVATIONS = WeakValueDictionary()
_ISSUED_A03_OWNER_ROOM_WITNESSES = WeakValueDictionary()
_A03_BRAIN_DOT_HEADER = "[AI COMMERCE A03 CREATIVE BRAIN WAKE]\n"

_PROJECT_ASSISTANT_DECISION = "(args) => { " + _GUARD + _PROJECT_BUBBLE_CANDIDATES + r"""
 const find = (selector, root = document) => [...root.querySelectorAll(selector)];
 const elVisible = el => {
   if (!el.getClientRects().length || el.closest('[hidden], [aria-hidden="true"], [inert]')) return false;
   for (let node = el; node; node = node.parentElement) {
     const style = getComputedStyle(node);
     if (style.visibility !== 'visible' || style.opacity === '0' || style.contentVisibility === 'hidden')
       return false;
   }
   return true;
 };
 const readbackOnly = args.reservedNewChat === true && args.project && args.directProject;
 const pinnedReadback = readbackOnly && args.pinnedNativeReadback === true;
 if (!args.documentClock || document.readyState !== 'complete' ||
     document.querySelectorAll('*').length > 20000 ||
     (!pinnedReadback && args.reservedNewChat && (!args.directProject || !args.project || !directProjectChat())) ||
     !sameDocument() || (pinnedReadback ? location.origin !== 'https://chatgpt.com' :
       !sameRoute() || !projectMatches()) || !accountMatches() ||
     surfaceBlocked(readbackOnly)) return {status: 'SURFACE_UNPROVEN'};
 const role = '[data-message-author-role]';
 const userSel = '[data-message-author-role="user"]';
 const assistantSel = '[data-turn="assistant"], [data-message-author-role="assistant"]';
 const excluded = 'form, nav, header, aside, button, [role="toolbar"], [contenteditable], [role="textbox"]';
 const sendFailure = '[data-testid*="send-error" i], [data-testid="retry-send-button"]';
 const failure = sendFailure + ', [data-testid*="stream-error" i], ' +
   '[data-testid*="response-error" i], [data-testid="conversation-turn-error"], [data-testid="retry-button"], ' +
   '[data-testid="retry-response-button"], [data-state="error"], [data-state="cancelled"], [data-message-status="error"]';
 const progress = '[aria-busy="true"], [role="progressbar"], [data-is-thinking="true"], ' +
   '[data-is-streaming="true"], [data-state="thinking"], [data-state="running"], .result-streaming, ' +
   '[data-testid*="thinking" i], [data-testid*="tool-call" i]';
 const stop = args.stop + ', [data-testid="stop-generating-button"], [data-testid="stop-streaming-button"], ' +
   'button[aria-label="Stop generating" i], button[aria-label="Stop streaming" i], ' +
   'button[aria-label="Dừng tạo"], button[aria-label="Dừng tạo phản hồi"]';
 const shows = (root, selector) => (root.matches(selector) && elVisible(root)) || find(selector, root).some(elVisible);
 const nodes = document.querySelectorAll(`main ${role}, main [data-user-message-bubble]`);
 if (nodes.length > 4096) return {status: 'SURFACE_UNPROVEN'};
 const userFound = [...nodes].filter(el => {
   if (args.reservedNewChat) {
     if (!el.matches('[data-user-message-bubble]') && el.matches(userSel) &&
         el.querySelector('[data-user-message-bubble]')) return false;
     return competingText(el);
   }
   if (el.matches('[data-user-message-bubble]') && !el.matches(role) && el.closest(userSel)) return false;
   return competingText(el);
 });
 if (userFound.length === 0) return {status: 'NO_USER_TURN'};
 if (userFound.length > 1) return {status: 'AMBIGUOUS_USER_TURN'};
 const userTurn = userFound[0];
 if (!elVisible(userTurn) || !equivalent(userTurn)) return {status: 'NO_USER_TURN'};
 const userAnchor = userTurn.closest('[data-turn="user"], [data-message-author-role="user"]') || userTurn;
 const composerForms = new Set(find(args.composer).map(el => el.closest('form')).filter(Boolean));
 const sendFailed = [...composerForms].some(form => shows(form, sendFailure)) ||
   find('main :is(' + sendFailure + ')').some(el => elVisible(el) && !el.closest(assistantSel + ', nav, header, aside'));
 if (sendFailed) return {status: 'RESPONSE_ERROR'};
 const activeStop = find(stop).some(el =>
   elVisible(el) && !el.closest(assistantSel + ', nav, header, aside') &&
   !el.disabled && el.getAttribute('aria-disabled') !== 'true');
 if (activeStop) return {status: 'STREAMING'};
 const turns = new Map();
 for (const el of find('main :is(' + assistantSel + ')')) {
   if (!elVisible(el) || el.closest(excluded)) continue;
   const turn = el.closest('[data-turn="assistant"]') || el;
   if (turn === userAnchor || !(userAnchor.compareDocumentPosition(turn) & Node.DOCUMENT_POSITION_FOLLOWING)) continue;
   if (!turns.has(turn) || el.matches('[data-message-author-role="assistant"]')) turns.set(turn, el);
 }
 const following = [...turns];
 if (following.length === 0) return {status: 'NO_ASSISTANT_TURN'};
 if (following.length > 1) return {status: 'AMBIGUOUS_ASSISTANT_TURN'};
 const [turn, el] = following[0];
 if (shows(turn, failure)) return {status: 'RESPONSE_ERROR'};
 if (shows(turn, progress)) return {status: 'STREAMING'};
 const text = (el.innerText ?? el.textContent ?? '').replace(/\r\n/g, '\n').trim();
 if (!text) return {status: 'NO_ASSISTANT_TURN'};
 const maxChars = Number.isSafeInteger(args.assistantMaxChars) && args.assistantMaxChars > 0 ? args.assistantMaxChars : 8192;
 if (text.length > maxChars) return {status: 'RESPONSE_TOO_LARGE'};
 return {status: 'COMPLETE', text};
}"""


def parse_pulse_assistant_response(
    raw_text: object, *, expected_request_sha256: str, expected_reservation_id: str,
) -> tuple[str, str, bytes, str]:
    """Fail-closed parser for a single bounded PULSE Review JSON assistant reply."""
    if type(raw_text) is not str:
        raise ValueError("PULSE_RESPONSE_INVALID")
    trimmed = raw_text.strip()
    if not trimmed:
        raise ValueError("PULSE_RESPONSE_INVALID")
    try:
        raw_bytes = trimmed.encode("utf-8")
    except UnicodeError:
        raise ValueError("PULSE_RESPONSE_INVALID") from None
    if len(raw_bytes) > _PULSE_RESPONSE_MAX_BYTES:
        raise ValueError("PULSE_RESPONSE_TOO_LARGE")

    def unique_pairs(items):
        out = {}
        for k, v in items:
            if k in out:
                raise ValueError("PULSE_RESPONSE_INVALID")
            out[k] = v
        return out

    def reject_constant(_value):
        raise ValueError("PULSE_RESPONSE_INVALID")

    try:
        parsed = json.loads(trimmed, object_pairs_hook=unique_pairs, parse_constant=reject_constant)
    except ValueError:
        raise ValueError("PULSE_RESPONSE_INVALID") from None
    if (type(parsed) is not dict
            or set(parsed.keys()) != {"request_sha256", "reservation_id", "decision", "rationale"}):
        raise ValueError("PULSE_RESPONSE_INVALID")
    if parsed["request_sha256"] != expected_request_sha256:
        raise ValueError("PULSE_RESPONSE_REQUEST_MISMATCH")
    if parsed["reservation_id"] != expected_reservation_id:
        raise ValueError("PULSE_RESPONSE_RESERVATION_MISMATCH")
    decision = parsed["decision"]
    if type(decision) is not str or decision not in _PULSE_DECISIONS:
        raise ValueError("PULSE_RESPONSE_INVALID")
    rationale = parsed["rationale"]
    if (type(rationale) is not str or "\x00" in rationale
            or not (0 < len(rationale.strip()) <= _PULSE_RATIONALE_MAX_CHARS)):
        raise ValueError("PULSE_RESPONSE_INVALID")
    return decision, rationale.strip(), raw_bytes, hashlib.sha256(raw_bytes).hexdigest()


def parse_a10_research_assistant_response(
    raw_text: object, *, expected_request_sha256: str, expected_reservation_id: str,
) -> tuple[dict, bytes, str]:
    """Fail-closed parser for a single bounded A10ResearchResult.v1 assistant reply (max 32768 bytes/chars)."""
    from ai_commerce.opportunity.core.models import OpportunityError, validate_research_result_bytes

    try:
        return validate_research_result_bytes(
            raw_text,
            expected_request_sha256=expected_request_sha256,
            expected_reservation_id=expected_reservation_id,
        )
    except OpportunityError as exc:
        raise ValueError(exc.code) from None


@dataclass(frozen=True, repr=False)
class A03BrainDotReturn:
    """Frozen A03 observation identity, not permission to send."""

    request_sha256: str
    reservation_id: str
    correlation_id: str

    def __post_init__(self):
        if (not all(type(v) is str and re.fullmatch(r"[0-9a-f]{64}", v) is not None
                    for v in (self.request_sha256, self.reservation_id))
                or type(self.correlation_id) is not str
                or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,191}", self.correlation_id) is None):
            raise ValueError("A03_BRAIN_DOT_REQUEST_INVALID")

    def manifest(self) -> str:
        return _A03_BRAIN_DOT_HEADER + json.dumps({
            "schema_version": "A03CreativeBrainRequest.v1",
            "request_sha256": self.request_sha256, "reservation_id": self.reservation_id,
            "correlation_id": self.correlation_id,
        }, sort_keys=True, separators=(",", ":"))

    def matches_request(self, message: str) -> bool:
        expected = self.manifest()
        return message == expected or message.startswith(expected + "\n")


def _parse_a03_brain_dot_envelope(raw_text: object, expected: A03BrainDotReturn) -> tuple[dict, bytes, str]:
    """Read only the exact JSON body extracted by the existing fenced-DOM verifier."""
    if type(raw_text) is not str:
        raise ValueError("A03_BRAIN_DOT_RESPONSE_INVALID")
    try:
        raw = raw_text.encode("utf-8", errors="strict")
    except UnicodeError:
        raise ValueError("A03_BRAIN_DOT_RESPONSE_INVALID") from None
    if len(raw) > _A03_BRAIN_DOT_MAX_BYTES:
        raise ValueError("A03_BRAIN_DOT_RESPONSE_TOO_LARGE")

    from ai_commerce.creative.brain_aggregate import parse_brain_wire
    from ai_commerce.creative._validation import CreativeValidationError

    try:
        data = parse_brain_wire(raw, request_sha256=expected.request_sha256,
                                reservation_id=expected.reservation_id,
                                correlation_id=expected.correlation_id)
    except CreativeValidationError as exc:
        code = ("A03_BRAIN_DOT_RESPONSE_BINDING_MISMATCH"
                if str(exc) == "A03 aggregate binding mismatch" else "A03_BRAIN_DOT_RESPONSE_INVALID")
        raise ValueError(code) from None
    return data, raw, hashlib.sha256(raw).hexdigest()


@dataclass(frozen=True, repr=False)
class TrainingDotReturn:
    """Frozen Training request/reservation identities; not Send authority."""

    request_sha256: str
    reservation_id: str
    round_id: str
    artifact_refs: tuple[str, str]
    outcome_version: int = 1

    def __post_init__(self):
        if (type(self.outcome_version) is not int or self.outcome_version not in (1, 2)
                or type(self.artifact_refs) is not tuple or len(self.artifact_refs) != 2
                or not all(_training_dot_digest(v) for v in (
                    self.request_sha256, self.reservation_id, self.round_id, *self.artifact_refs,
                )) or self.artifact_refs[0] == self.artifact_refs[1]):
            raise ValueError("TRAINING_DOT_REQUEST_INVALID")

    def _wire_identity(self) -> dict:
        return {"request_sha256": self.request_sha256, "reservation_id": self.reservation_id,
                "round_id": self.round_id}

    @property
    def response_max_bytes(self) -> int:
        return _TRAINING_DOT_MAX if self.outcome_version == 1 else _TRAINING_DOT_V2_MAX

    def request_manifest(self) -> str:
        """Exact USER wire prefix; the caller owns the entire saved prompt digest."""
        return _TRAINING_DOT_HEADER + json.dumps({
            "schema_version": f"TrainingDotRequest.v{self.outcome_version}", **self._wire_identity(),
            "artifact_refs": list(self.artifact_refs),
        }, sort_keys=True, separators=(",", ":"))

    def matches_request(self, message: str) -> bool:
        if not message.startswith(_TRAINING_DOT_HEADER):
            return False
        expected = self.request_manifest()
        return message == expected or message.startswith(expected + "\n")


@dataclass(frozen=True, repr=False)
class TrainingDotOutcome:
    artifact_digests: tuple[str, str]
    grade_receipt_hint: str | None  # Copyable hint, never an authenticated grade.
    artifact_bytes: tuple[bytes, bytes] | None = field(default=None, repr=False)  # V2 ordered UTF-8.


def _training_dot_digest(value: object) -> bool:
    return type(value) is str and _TRAINING_DOT_DIGEST.fullmatch(value) is not None


def _parse_training_dot_outcome(
    raw_text: object, expected: TrainingDotReturn,
) -> tuple[TrainingDotOutcome, bytes, str]:
    def unique_pairs(items):
        value = {}
        for key, item in items:
            if key in value:
                raise ValueError("TRAINING_DOT_RESPONSE_INVALID")
            value[key] = item
        return value

    def reject_constant(_value):
        raise ValueError("TRAINING_DOT_RESPONSE_INVALID")

    if type(raw_text) is not str or type(expected) is not TrainingDotReturn:
        raise ValueError("TRAINING_DOT_RESPONSE_INVALID")
    limit = expected.response_max_bytes
    if len(raw_text) > limit:
        raise ValueError("TRAINING_DOT_RESPONSE_TOO_LARGE")
    try:
        raw_bytes = raw_text.encode("utf-8")
    except UnicodeError:
        raise ValueError("TRAINING_DOT_RESPONSE_INVALID") from None
    if expected.outcome_version == 2 and len(raw_bytes) > limit:
        raise ValueError("TRAINING_DOT_RESPONSE_TOO_LARGE")
    try:
        value = json.loads(raw_text, object_pairs_hook=unique_pairs, parse_constant=reject_constant)
    except (ValueError, RecursionError):
        raise ValueError("TRAINING_DOT_RESPONSE_INVALID") from None
    if len(raw_bytes) > limit:
        raise ValueError("TRAINING_DOT_RESPONSE_TOO_LARGE")
    identity = expected._wire_identity()
    required = {"schema_version", *identity, "artifacts"}
    if expected.outcome_version == 1:
        required.add("grade_receipt_hint")
    if (type(value) is not dict or set(value) != required
            or value["schema_version"] != f"TrainingDotOutcome.v{expected.outcome_version}"):
        raise ValueError("TRAINING_DOT_RESPONSE_INVALID")
    if any(value[key] != v for key, v in identity.items()):
        raise ValueError("TRAINING_DOT_RESPONSE_BINDING_MISMATCH")
    artifacts = value["artifacts"]
    if type(artifacts) is not list or len(artifacts) != 2:
        raise ValueError("TRAINING_DOT_RESPONSE_INVALID")
    if expected.outcome_version == 1:
        hint = value["grade_receipt_hint"]
        if (any(type(item) is not dict or set(item) != {"artifact_ref", "sha256"}
                or item["artifact_ref"] != ref or not _training_dot_digest(item["sha256"])
                for item, ref in zip(artifacts, expected.artifact_refs))
                or (hint is not None and not _training_dot_digest(hint))):
            raise ValueError("TRAINING_DOT_RESPONSE_INVALID")
        outcome = TrainingDotOutcome((artifacts[0]["sha256"], artifacts[1]["sha256"]), hint)
    else:
        payloads = []
        for item, ref in zip(artifacts, expected.artifact_refs):
            if (type(item) is not dict or set(item) != {"artifact_ref", "payload"}
                    or item["artifact_ref"] != ref or type(item["payload"]) is not str):
                raise ValueError("TRAINING_DOT_RESPONSE_INVALID")
            payload = item["payload"]
            try:
                arm_bytes = payload.encode("utf-8")
            except UnicodeError:
                raise ValueError("TRAINING_DOT_RESPONSE_INVALID") from None
            if len(arm_bytes) > _TRAINING_DOT_V2_ARM_MAX:
                raise ValueError("TRAINING_DOT_RESPONSE_TOO_LARGE")
            try:
                arm = json.loads(payload, object_pairs_hook=unique_pairs, parse_constant=reject_constant)
            except (ValueError, RecursionError):
                raise ValueError("TRAINING_DOT_RESPONSE_INVALID") from None
            if type(arm) is not dict or not arm:
                raise ValueError("TRAINING_DOT_RESPONSE_INVALID")
            payloads.append(arm_bytes)
        first, second = payloads
        outcome = TrainingDotOutcome(
            (hashlib.sha256(first).hexdigest(), hashlib.sha256(second).hexdigest()),
            None, (first, second),
        )
    return outcome, raw_bytes, hashlib.sha256(raw_bytes).hexdigest()

def _project_draft_present(page) -> bool:
    result = page.evaluate(_PROJECT_DRAFT_PRESENT, {"composer": _COMPOSER})
    if type(result) is not bool:
        raise ValueError("PROJECT_DRAFT_CHECK_UNPROVEN")
    return result


_OBSERVER_CHECK = "(args) => { " + _GUARD + """
 if (location.href.replace(/\\/$/,'') !== args.url) return 'TARGET_PAGE_CHANGED';
 if (visible('main').length !== 1 || visible(args.login).length ||
     visible(args.work).length) return 'SURFACE_UNPROVEN';
 const boxes = visible(composerSel);
 if (boxes.length !== 1 || boxes[0].getAttribute('aria-disabled') === 'true')
   return 'SURFACE_UNPROVEN';
 if (visible(args.stop).length) return 'GENERATION_ACTIVE';
 if (args.profile_id) {
   const p = document.querySelector('[data-profile-id]');
   if (!p || !p.getAttribute('data-profile-id')) return 'PROFILE_UNPROVEN';
   if (p.getAttribute('data-profile-id') !== args.profile_id) return 'PROFILE_MISMATCH';
 }
 if (args.account_id) {
   const a = document.querySelector('[data-account-id]');
   if (!a || !a.getAttribute('data-account-id')) return 'ACCOUNT_UNPROVEN';
   if (a.getAttribute('data-account-id') !== args.account_id) return 'ACCOUNT_MISMATCH';
 }
 return 'READY';
}"""

_SEARCH_MARKER = """(args) => {
  const marker = args.marker;
  const isVis = (el) => {
    if (!el || el.nodeType !== 1) return false;
    try {
      if (typeof getComputedStyle === 'function') {
        const s = getComputedStyle(el);
        if (!s || s.visibility === 'hidden' || s.display === 'none') return false;
      }
    } catch (e) {}
    if (typeof el.getClientRects === 'function') {
      return el.getClientRects().length > 0;
    }
    return true;
  };

  const isDraftOrWidget = (el) => {
    if (!el || typeof el.closest !== 'function') return false;
    return !!el.closest('[contenteditable="true"], textarea, input, [role="textbox"], form, nav, header, button, [role="toolbar"], [role="navigation"]');
  };

  const isAssistant = (el) => {
    if (!el || typeof el.closest !== 'function') return false;
    return !!el.closest('[data-message-author-role="assistant"]');
  };

  const getUserMessageContainer = (el) => {
    if (!el || typeof el.closest !== 'function') return null;
    return el.closest('[data-message-author-role="user"], [data-user-message-bubble]');
  };

  const getMessageId = (container) => {
    if (!container) return null;
    const msgEl = (typeof container.closest === 'function' ? (container.closest('[data-message-id], [data-turn-id]') || container) : container);
    let mid = null;
    if (typeof msgEl.getAttribute === 'function') {
      mid = msgEl.getAttribute('data-message-id') || msgEl.getAttribute('data-turn-id');
    }
    if (typeof mid === 'string' && /^[0-9a-zA-Z._-]{1,64}$/.test(mid)) {
      return mid;
    }
    return null;
  };

  const candidates = [...document.querySelectorAll('*')].filter(isVis);
  let totalOccurrences = 0;
  const trustworthyMatches = [];
  const seenContainers = new Set();

  for (const el of candidates) {
    const text = (el.textContent || '').replace(/\\r\\n/g, '\\n').trim();
    if (text === marker) {
      const children = [...(el.children || el.childNodes || [])].filter(c => c.nodeType === 1);
      const childMatch = children.some(c => (c.textContent || '').replace(/\\r\\n/g, '\\n').trim() === marker);
      if (childMatch) {
        continue;
      }
      totalOccurrences++;

      if (isDraftOrWidget(el)) {
        continue;
      }
      if (isAssistant(el)) {
        continue;
      }
      const container = getUserMessageContainer(el);
      if (!container || !isVis(container)) {
        continue;
      }
      const msgId = getMessageId(container);
      if (!msgId) {
        continue;
      }
      if (seenContainers.has(container)) {
        continue;
      }
      seenContainers.add(container);
      trustworthyMatches.push({ message_id: msgId });
    }
  }

  return {
    matches: trustworthyMatches,
    total: totalOccurrences,
    ambiguous: totalOccurrences > 1
  };
}"""



def _doorbell_text(event_id: str, repository: str, *, send_only: bool = False,
                   fixed_check_test: bool = False) -> str:
    """Bounded exact Wake text; opt-in test only sends literal 'kiểm tra'."""
    if fixed_check_test:
        if send_only is not True or repository != "trung-via/ai-commerce":
            raise ValueError("DOORBELL_TEST_SCOPE_INVALID")
        return "kiểm tra"
    lines = [
        "[AI COMMERCE LOCAL CHAT WAKE]",
        "event_id: " + event_id,
        "repository: " + repository,
    ]
    if send_only:
        lines.extend(("delivery_scope: send_only",
                      "fresh_brain_sync_required: false",
                      "automation_followup_requested: false"))
    else:
        # Historical text shape remains available for old read-only fixtures.
        lines.append("fresh_brain_sync_required: true")
    return "\n".join(lines)


def _is_windows() -> bool:
    return os.name == "nt"


class BrowserInventory(Protocol):
    def pages(self, endpoint: str): ...


class _PlaywrightInventory:
    @contextmanager
    def _browser(self, endpoint: str):
        from playwright.sync_api import sync_playwright
        with sync_playwright() as playwright:
            browser = playwright.chromium.connect_over_cdp(endpoint, timeout=10000)
            yield browser  # Disconnect the CDP client only, never close Chrome.

    @contextmanager
    def pages(self, endpoint: str):
        # Existing probes and Send remain attach-only.
        with self._browser(endpoint) as browser:
            yield [page for context in browser.contexts for page in context.pages]

    @contextmanager
    def contexts(self, endpoint: str):
        # Read only; separate contexts must not be confused as one account.
        with self._browser(endpoint) as browser:
            yield list(browser.contexts)

    def preload(self, binding: ResolvedBinding, *, current_binding=None, before_open=None) -> str:
        """Auto-load exactly the private, enrolled chat; no Send or tab hijack.

        Only used after the existing operator/D2 authorization. A unique Chrome
        context is needed to create a new tab, and redirects fail closed.
        """
        if (not _is_windows() or type(binding) is not ResolvedBinding or
                type(binding.chat_url) is not str or
                _CHAT.fullmatch(binding.chat_url) is None or
                not _endpoint(binding.cdp_endpoint) or
                urlsplit(binding.cdp_endpoint).port != 9444):
            return "PRELOAD_ROUTE_INVALID"
        if ((current_binding is not None and not callable(current_binding))
                or (before_open is not None and not callable(before_open))):
            return "PRELOAD_ROUTE_INVALID"
        try:
            if current_binding is not None and current_binding() != binding:
                return "PRELOAD_ROUTE_CHANGED"
            with self._browser(binding.cdp_endpoint) as browser:
                contexts = list(browser.contexts)
                # Even a matching tab in one of two contexts is not a
                # uniquely authenticated browser/account for WH-05.
                if len(contexts) != 1:
                    return "PRELOAD_CONTEXT_AMBIGUOUS"
                pages = list(contexts[0].pages)
                matches = [page for page in pages
                           if isinstance(page.url, str) and
                           page.url.rstrip("/") == binding.chat_url]
                if len(matches) > 1:
                    return "PRELOAD_EXACT_CHAT_AMBIGUOUS"
                if current_binding is not None and current_binding() != binding:
                    return "PRELOAD_ROUTE_CHANGED"
                if matches:
                    outcome = _preload_surface_code(matches[0])
                    if current_binding is not None and current_binding() != binding:
                        return "PRELOAD_ROUTE_CHANGED"
                    return "EXACT_CHAT_PRESENT" if outcome == "CANDIDATE_READY" else outcome
                # Never navigate the currently active, latest, or other tab.
                if before_open is not None:
                    before_open()
                    if list(browser.contexts) != contexts or any(
                        isinstance(page.url, str) and page.url.rstrip("/") == binding.chat_url
                        for page in contexts[0].pages
                    ):
                        return "PRELOAD_ROUTE_CHANGED"
                new_page = contexts[0].new_page()
                try:
                    new_page.goto(binding.chat_url,
                                  wait_until="domcontentloaded", timeout=15000)
                except Exception:
                    # It may have navigated despite timeout: no automatic retry.
                    return "PRELOAD_NAVIGATION_UNKNOWN"
                if new_page.url.rstrip("/") != binding.chat_url:
                    return "PRELOAD_NAVIGATION_UNVERIFIED"
                if current_binding is not None and current_binding() != binding:
                    return "PRELOAD_ROUTE_CHANGED"
                outcome = _preload_surface_code(new_page)
                if current_binding is not None and current_binding() != binding:
                    return "PRELOAD_ROUTE_CHANGED"
                return "EXACT_CHAT_OPENED" if outcome == "CANDIDATE_READY" else outcome
        except Exception:
            return "PRELOAD_CDP_UNAVAILABLE"



# This script returns an enum, not transcript, account/session, cookies or URL.
_CHAT_A_READ_ONLY_SURFACE = """
() => {
  const visible = sel => [...document.querySelectorAll(sel)].filter(el =>
    el.getClientRects().length > 0 && getComputedStyle(el).visibility === 'visible');
  if (location.origin !== 'https://chatgpt.com' || visible('main').length !== 1 ||
      visible('[data-testid="login-button"], a[href^="/auth/login"]').length ||
      visible('[data-workspace-type="team"], [data-workspace-type="enterprise"], [data-workspace-type="business"], [data-testid="work-composer"]').length ||
      visible('[data-testid="stop-button"]').length) return 'SURFACE_UNPROVEN';
  const editors = visible('#prompt-textarea[contenteditable="true"], main form [contenteditable="true"][role="textbox"][aria-multiline="true"]');
  if (editors.length !== 1 || editors[0].getAttribute('aria-disabled') === 'true')
    return 'SURFACE_UNPROVEN';
  const box = editors[0];
  if (box.textContent !== '') return 'DRAFT_PRESENT';
  const forms = [];
  for (let p = box.parentElement; p; p = p.parentElement)
    if (p.tagName === 'FORM') forms.push(p);
  return forms.length === 1 ? 'CANDIDATE_READY' : 'SURFACE_UNPROVEN';
}
"""


def _preload_surface_code(page) -> str:
    """WH-05: check the actual exact-chat login/composer, never just its URL.

    This cannot establish account/session identity or authorize a Wake Send.
    A draft, loading/login surface, or failed read must stop before staging.
    """
    try:
        code = page.evaluate(_CHAT_A_READ_ONLY_SURFACE)
    except Exception:
        return "PRELOAD_SURFACE_UNPROVEN"
    if code == "CANDIDATE_READY":
        return code
    return "PRELOAD_DRAFT_PRESENT" if code == "DRAFT_PRESENT" else "PRELOAD_SURFACE_UNPROVEN"


def probe_chat_a_candidate(*, endpoint: str = "http://127.0.0.1:9444",
                           inventory=None) -> str:
    """Bounded native read of one open ChatGPT tab, NOT authenticated Chat A.

    This generic singleton probe has no precommitted exact-URL selector.
    No Send, navigation, page creation, private URL output or live-origin grant.
    """
    if not _is_windows() or type(endpoint) is not str or endpoint != "http://127.0.0.1:9444":
        return "NATIVE_DESKTOP_UNPROVEN"
    source = inventory if inventory is not None else _PlaywrightInventory()
    if not callable(getattr(source, "contexts", None)):
        return "CONTEXT_UNPROVEN"
    try:
        with source.contexts(endpoint) as contexts:
            if len(contexts) != 1:
                return "CONTEXT_UNPROVEN"
            pages = list(contexts[0].pages)
            if len(pages) > 32:
                return "CONTEXT_UNPROVEN"
            matches = [p for p in pages
                       if isinstance(getattr(p, "url", None), str)
                       and _CHAT.fullmatch(p.url.rstrip("/")) is not None]
            if len(matches) != 1:
                return ("MULTIPLE_CHAT_CANDIDATES" if matches
                        else "CHAT_A_CANDIDATE_NOT_FOUND")
            result = matches[0].evaluate(_CHAT_A_READ_ONLY_SURFACE)
            if result == "CANDIDATE_READY":
                return "CHAT_A_CANDIDATE_PRESENT_UNATTESTED"
            return "DRAFT_PRESENT" if result == "DRAFT_PRESENT" else "SURFACE_UNPROVEN"
    except Exception:
        # Raw Playwright exceptions can include private URLs/paths. Suppress.
        return "CDP_READ_UNAVAILABLE"


# WH03 test-only signal. Intentionally not the eventual workflow registration
# interface; a user-visible signal by itself cannot authenticate ChatGPT.
# Read only exact synthetic test markers from displayed USER message bubbles,
# never return their value, another message, route URL or account data.
_WH03_TEST_SIGNAL_DOM = """
() => {
  const signal = /^WAKEHUB_TEST_REGISTER_V1:[0-9a-f]{64}$/;
  const isVisible = el => {
    if (!el || el.nodeType !== 1 || !el.getClientRects().length) return false;
    const style = getComputedStyle(el);
    return style && style.visibility === 'visible' && style.display !== 'none';
  };
  const nodes = [...document.querySelectorAll('*')];
  if (nodes.length > 20000) return 'TEST_SIGNAL_SCOPE_UNPROVEN';
  let total = 0, trusted = 0;
  const containers = new Set();
  for (const el of nodes) {
    if (!isVisible(el)) continue;
    const text = (el.textContent || '').trim();
    if (!signal.test(text)) continue;
    const children = [...(el.children || [])].filter(isVisible);
    if (children.some(child => signal.test((child.textContent || '').trim())))
      continue; // only count one leaf per visible occurrence
    total++;
    const excluded = el.closest('form,nav,header,button,textarea,input,[contenteditable="true"],[role="textbox"],[role="toolbar"],[role="navigation"]');
    if (excluded || el.closest('[data-message-author-role="assistant"]')) continue;
    const user = el.closest('[data-message-author-role="user"],[data-user-message-bubble]');
    if (!isVisible(user)) continue;
    const turn = user.closest('[data-message-id],[data-turn-id]') || user;
    const id = turn.getAttribute('data-message-id') || turn.getAttribute('data-turn-id');
    if (typeof id !== 'string' || !/^[0-9a-zA-Z._-]{1,64}$/.test(id)) continue;
    if (!containers.has(turn)) { containers.add(turn); trusted++; }
  }
  if (total === 0) return 'TEST_SIGNAL_NOT_FOUND';
  if (total !== 1 || trusted !== 1) return 'TEST_SIGNAL_AMBIGUOUS';
  return 'TEST_SIGNAL_PRESENT_UNATTESTED';
}
"""


def probe_wh03_test_registration_signal(*, endpoint: str = "http://127.0.0.1:9444",
                                        inventory=None) -> str:
    """Observe one explicit fresh-looking Chat A test signal; no enrollment.

    This DOES NOT prove freshness, private account, complete search domain,
    authenticated Chat A or native Send authority. Registration remains pending
    until a separately approved private owner binds the origin.
    This generic singleton probe is not the precommitted exact-URL reader.
    """
    if not _is_windows() or type(endpoint) is not str or endpoint != "http://127.0.0.1:9444":
        return "NATIVE_DESKTOP_UNPROVEN"
    source = inventory if inventory is not None else _PlaywrightInventory()
    if not callable(getattr(source, "contexts", None)):
        return "CONTEXT_UNPROVEN"
    try:
        with source.contexts(endpoint) as contexts:
            if len(contexts) != 1:
                return "CONTEXT_UNPROVEN"
            pages = list(contexts[0].pages)
            if len(pages) > 32:
                return "CONTEXT_UNPROVEN"
            matches = [p for p in pages
                       if isinstance(getattr(p, "url", None), str)
                       and _CHAT.fullmatch(p.url.rstrip("/")) is not None]
            if len(matches) != 1:
                return ("MULTIPLE_CHAT_CANDIDATES" if matches
                        else "CHAT_A_CANDIDATE_NOT_FOUND")
            page = matches[0]
            guard = page.evaluate(_CHAT_A_READ_ONLY_SURFACE)
            if guard != "CANDIDATE_READY":
                return "DRAFT_PRESENT" if guard == "DRAFT_PRESENT" else "SURFACE_UNPROVEN"
            observed = page.evaluate(_WH03_TEST_SIGNAL_DOM)
            if observed in ("TEST_SIGNAL_NOT_FOUND", "TEST_SIGNAL_AMBIGUOUS",
                            "TEST_SIGNAL_PRESENT_UNATTESTED",
                            "TEST_SIGNAL_SCOPE_UNPROVEN"):
                return observed
            return "TEST_SIGNAL_SCOPE_UNPROVEN"
    except Exception:
        # Suppress Playwright exception text; private routes may appear in it.
        return "CDP_READ_UNAVAILABLE"




# Test-only WH03 precommit-aware reader. A validated *value object* is not
# private issuance or native authority. Its owner must load an immutable,
# one-use attempt from a separately enrolled private rendezvous store.
# Never select an arbitrary marker from the DOM or a public GitHub Issue.
@dataclass(frozen=True, repr=False)
class WH03SignalCommitment:
    registration_id: str
    marker_digest: str
    chat_url: str
    generation: int
    issued_ms: int
    expires_ms: int
    consumed: bool = False


_WH03_COMMITTED_SIGNAL_DOM = """
async (args) => {
  if (!args || typeof args.digest !== 'string' ||
      !/^[0-9a-f]{64}$/.test(args.digest))
    return 'TEST_COMMITMENT_INVALID';
  if (!globalThis.crypto || !crypto.subtle ||
      typeof TextEncoder !== 'function')
    return 'TEST_SIGNAL_SCOPE_UNPROVEN';
  const signal = /^WAKEHUB_TEST_REGISTER_V1:[0-9a-f]{64}$/;
  const visible = el => {
    if (!el || el.nodeType !== 1 || !el.getClientRects().length) return false;
    const style = getComputedStyle(el);
    if (!style || style.visibility !== 'visible' || style.display === 'none') return false;
    if (args.strict) {
      if (!el.closest('main') || el.closest('[hidden],[inert],[aria-hidden="true"]')) return false;
      for (let node = el; node; node = node.parentElement) {
        const current = getComputedStyle(node);
        if (current.opacity === '0' || current.visibility !== 'visible' ||
            current.contentVisibility === 'hidden') return false;
      }
    }
    return true;
  };
  const nodes = [...document.querySelectorAll('*')];
  if (nodes.length > 20000) return 'TEST_SIGNAL_SCOPE_UNPROVEN';
  let occurrences = 0, userTurns = 0;
  const visited = new Set();
  for (const el of nodes) {
    if (!args.strict && !visible(el)) continue;
    const text = (el.textContent || '').trim();
    if (!signal.test(text)) continue;
    const children = [...(el.children || [])];
    if (children.some(child => (args.strict || visible(child)) && signal.test((child.textContent || '').trim())))
      continue;
    const bytes = new TextEncoder().encode(text);
    const digest = [...new Uint8Array(await crypto.subtle.digest('SHA-256', bytes))]
      .map(x => x.toString(16).padStart(2,'0')).join('');
    // Old registrations use different commitments. Ignore them; do NOT
    // count an old marker as this attempt or let it block an eligible one.
    if (digest !== args.digest) continue;
    occurrences++;
    if (!visible(el)) continue;
    if (el.closest('form,nav,header,button,textarea,input,[contenteditable="true"],[role="textbox"],[role="toolbar"],[role="navigation"]') ||
        el.closest('[data-message-author-role="assistant"]')) continue;
    const user = el.closest(args.strict ? '[data-message-author-role="user"]' :
      '[data-message-author-role="user"],[data-user-message-bubble]');
    if (!visible(user)) continue;
    const turn = user.closest('[data-message-id],[data-turn-id]') || user;
    const id = turn.getAttribute('data-message-id') || turn.getAttribute('data-turn-id');
    if (typeof id !== 'string' || !/^[0-9a-zA-Z._-]{1,64}$/.test(id))
      continue;
    if (!visited.has(turn)) { visited.add(turn); userTurns++; }
  }
  if (occurrences === 0) return 'TEST_SIGNAL_NOT_FOUND';
  if (occurrences !== 1 || userTurns !== 1) return 'TEST_SIGNAL_AMBIGUOUS';
  return 'TEST_SIGNAL_MATCH_UNATTESTED';
}
"""



@dataclass(frozen=True, repr=False)
class WH03PreparedRegistration:
    """Private value for an independently enrolled same-chat signal carrier."""
    registration_id: str
    marker: str
    expires_ms: int


class WH03TestRegistrationLedger:
    """Small test-only private ledger. No native authority is supplied here.

    Each attempt gets its own random marker. Historical attempt records remain
    distinct, so prior Chat A markers never count toward a newer registration.
    A source-only mock authority is NOT evidence of native ChatGPT identity.
    """
    _STATES = frozenset({"PENDING", "OBSERVING", "SIGNAL_OBSERVED",
                         "TEST_REGISTERED", "HOLD"})

    def __init__(self, state_path: Path, repository_root: Path, *,
                 authority: OriginAuthority | None = None):
        self.authority = authority
        self._state = PrivateJsonState(
            Path(state_path), Path(repository_root),
            label="WH03_TEST_REGISTRATION", max_bytes=131072)

    def _authorized(self, attestation, operation: str, context: dict) -> None:
        if (type(attestation) is not LocalCallerAttestation or
                not attestation.is_trusted(
                    authority=self.authority, operation=operation,
                    context=context)):
            raise OriginError("TEST_REGISTRATION_AUTHORITY_REQUIRED")

    @classmethod
    def _read(cls, transaction) -> dict:
        data = transaction.read({"version": 1, "registrations": {}})
        if (type(data) is not dict or set(data) != {"version", "registrations"} or
                type(data["version"]) is not int or data["version"] != 1 or
                type(data["registrations"]) is not dict or len(data["registrations"]) > 64):
            raise OriginError("TEST_REGISTRATION_STATE_INVALID")
        digests = set()
        for registration_id, item in data["registrations"].items():
            if (not isinstance(registration_id, str) or
                    re.fullmatch(r"[0-9a-f]{32}", registration_id) is None or
                    type(item) is not dict or set(item) != {
                        "registration_id", "marker_digest", "chat_url",
                        "generation", "issued_ms", "expires_ms", "phase"} or
                    item["registration_id"] != registration_id or
                    item["phase"] not in cls._STATES):
                raise OriginError("TEST_REGISTRATION_STATE_INVALID")
            c = WH03SignalCommitment(registration_id=item["registration_id"],
                                     marker_digest=item["marker_digest"],
                                     chat_url=item["chat_url"],
                                     generation=item["generation"],
                                     issued_ms=item["issued_ms"],
                                     expires_ms=item["expires_ms"])
            if (_wh03_commitment_gate_shape(c) != "READY" or
                    c.marker_digest in digests):
                raise OriginError("TEST_REGISTRATION_STATE_INVALID")
            digests.add(c.marker_digest)
        return data

    def prepare(self, *, chat_url: str, generation: int,
                attestation: LocalCallerAttestation | None,
                lease_seconds: int = 90) -> WH03PreparedRegistration:
        """Commit to private state BEFORE a trusted same-chat carrier emits."""
        if (type(chat_url) is not str or _CHAT.fullmatch(chat_url) is None or
                type(generation) is not int or generation < 1 or
                type(lease_seconds) is not int or not 1 <= lease_seconds <= 300):
            raise OriginError("TEST_REGISTRATION_INPUT_INVALID")
        self._authorized(attestation, "test_registration_prepare",
                         {"chat_url": chat_url, "generation": generation})
        try:
            with self._state.locked() as transaction:
                data = self._read(transaction)
                if len(data["registrations"]) >= 64:
                    raise OriginError("TEST_REGISTRATION_STORE_FULL")
                registration_id = secrets.token_hex(16)
                marker = "WAKEHUB_TEST_REGISTER_V1:" + secrets.token_hex(32)
                digest = hashlib.sha256(marker.encode("ascii")).hexdigest()
                if registration_id in data["registrations"] or any(
                    x["marker_digest"] == digest for x in data["registrations"].values()
                ):
                    raise OriginError("TEST_REGISTRATION_REPLAY")
                now = time.time_ns() // 1_000_000
                data["registrations"][registration_id] = {
                    "registration_id": registration_id,
                    "marker_digest": digest, "chat_url": chat_url,
                    "generation": generation, "issued_ms": now,
                    "expires_ms": now + lease_seconds * 1000,
                    "phase": "PENDING",
                }
                transaction.write(data)
                return WH03PreparedRegistration(registration_id, marker,
                                                now + lease_seconds * 1000)
        except PrivateStateError as exc:
            raise OriginError("TEST_REGISTRATION_STORE_UNAVAILABLE") from exc

    def observe(self, *, registration_id: str,
                attestation: LocalCallerAttestation | None,
                inventory=None) -> str:
        """One-shot CDP read; pre-write OBSERVING prevents ambiguous replays."""
        self._authorized(attestation, "test_registration_observe",
                         {"registration_id": registration_id})
        try:
            with self._state.locked() as transaction:
                data = self._read(transaction)
                record = data["registrations"].get(registration_id)
                if record is None:
                    return "TEST_REGISTRATION_NOT_FOUND"
                if record["phase"] != "PENDING":
                    return "TEST_REGISTRATION_REPLAY"
                value = WH03SignalCommitment(**{
                    k: record[k] for k in ("registration_id", "marker_digest",
                        "chat_url", "generation", "issued_ms", "expires_ms")})
                gate = _wh03_commitment_gate(value)
                if gate != "READY":
                    record["phase"] = "HOLD"
                    transaction.write(data)
                    return gate
                record["phase"] = "OBSERVING"
                transaction.write(data)  # durable boundary before browser read
                try:
                    result = probe_wh03_committed_registration_signal(
                        commitment=value, inventory=inventory)
                except Exception:
                    result = "CDP_READ_UNAVAILABLE"
                record["phase"] = ("SIGNAL_OBSERVED" if
                                   result == "TEST_SIGNAL_MATCH_UNATTESTED"
                                   else "HOLD")
                transaction.write(data)
                return result
        except PrivateStateError:
            return "TEST_REGISTRATION_STORE_UNAVAILABLE"

    def complete(self, *, registration_id: str,
                 origin: PrivateOriginSnapshot,
                 attestation: LocalCallerAttestation | None) -> str:
        """Requires independently enrolled native exact-chat proof verifier.

        The browser text matcher alone never returns TEST_REGISTERED. The
        authority must independently verify exact account/profile/session,
        complete private search domain, origin and caller custody; a public
        Issue/marker/boolean cannot implement this native decision.
        """
        self._authorized(attestation, "test_registration_complete",
                         {"registration_id": registration_id})
        try:
            with self._state.locked() as transaction:
                data = self._read(transaction)
                record = data["registrations"].get(registration_id)
                if record is None:
                    return "TEST_REGISTRATION_NOT_FOUND"
                if record["phase"] != "SIGNAL_OBSERVED":
                    return "TEST_REGISTRATION_NOT_VERIFIED"
                if (not _valid_origin(origin) or
                        origin.chat_url != record["chat_url"] or
                        origin.generation != record["generation"] or
                        origin.cdp_endpoint != "http://127.0.0.1:9444"):
                    return "TEST_CHAT_ROUTE_MISMATCH"
                if time.time_ns() // 1_000_000 >= record["expires_ms"]:
                    record["phase"] = "HOLD"
                    transaction.write(data)
                    return "TEST_COMMITMENT_EXPIRED"
                verifier = getattr(self.authority,
                                   "authenticate_wh03_test_registration", None)
                # Enrollment/implementation of this exact private native owner
                # is a separate effect: not present in the Skills/GitHub source.
                if not callable(verifier):
                    return "TEST_CHAT_ORIGIN_UNATTESTED"
                try:
                    proof = verifier(registration_id=registration_id,
                                     record=dict(record), origin=origin)
                except Exception:
                    return "TEST_CHAT_ORIGIN_UNATTESTED"
                if proof is not True:
                    return "TEST_CHAT_ORIGIN_UNATTESTED"
                record["phase"] = "TEST_REGISTERED"
                transaction.write(data)
                return "TEST_REGISTERED"
        except PrivateStateError:
            return "TEST_REGISTRATION_STORE_UNAVAILABLE"


def _wh03_commitment_gate_shape(value: WH03SignalCommitment, *, max_lease_ms: int | None = 300_000) -> str:
    """Validate immutable commitment shape, excluding wall-clock expiry."""
    if (type(value) is not WH03SignalCommitment or
            type(value.registration_id) is not str or
            re.fullmatch(r"[a-z0-9][a-z0-9._-]{7,63}", value.registration_id) is None or
            type(value.marker_digest) is not str or
            re.fullmatch(r"[0-9a-f]{64}", value.marker_digest) is None or
            type(value.chat_url) is not str or
            _CHAT.fullmatch(value.chat_url) is None or
            type(value.generation) is not int or value.generation < 1 or
            type(value.issued_ms) is not int or
            type(value.expires_ms) is not int or
            value.issued_ms >= value.expires_ms or
            (max_lease_ms is not None and value.expires_ms - value.issued_ms > max_lease_ms) or
            type(value.consumed) is not bool):
        return "TEST_COMMITMENT_INVALID"
    if value.consumed:
        return "TEST_COMMITMENT_REPLAY"
    return "READY"


def _wh03_commitment_gate(value: WH03SignalCommitment | None, *, max_lease_ms: int | None = 300_000) -> str:
    if value is None:
        return "TEST_COMMITMENT_REQUIRED"
    shape = _wh03_commitment_gate_shape(value, max_lease_ms=max_lease_ms)
    if shape != "READY":
        return shape
    now_ms = time.time_ns() // 1_000_000
    if now_ms < value.issued_ms:
        return "TEST_COMMITMENT_NOT_ACTIVE"
    if now_ms >= value.expires_ms:
        return "TEST_COMMITMENT_EXPIRED"
    return "READY"


def probe_wh03_committed_registration_signal(
    *, commitment: WH03SignalCommitment | None = None,
    endpoint: str = "http://127.0.0.1:9444", inventory=None
) -> str:
    """Observe only the current precommitted attempt and exact local Chat A.

    Caller-provided commitments do not prove issuer, account, full search
    domain, fresh user consent, private custody or a registered origin.
    URL selection is syntactic only: it cannot rule out a copied marker in
    another tab or a closed/unloaded chat, or attest account/profile/session.
    This read never sends, enrolls, or exports marker/chat/session data.
    The fixed GitHub operator must HOLD until an authenticated private owner
    supplies and consumes an independently issued, one-shot commitment.
    """
    gate = _wh03_commitment_gate(commitment)
    if gate != "READY":
        return gate
    if not _is_windows() or type(endpoint) is not str or endpoint != "http://127.0.0.1:9444":
        return "NATIVE_DESKTOP_UNPROVEN"
    source = inventory if inventory is not None else _PlaywrightInventory()
    if not callable(getattr(source, "contexts", None)):
        return "CONTEXT_UNPROVEN"
    try:
        with source.contexts(endpoint) as contexts:
            if len(contexts) != 1:
                return "CONTEXT_UNPROVEN"
            pages = list(contexts[0].pages)
            if len(pages) > 32:
                return "CONTEXT_UNPROVEN"
            # Inventory URL strings only. Other ChatGPT tabs are outside this
            # attempt's DOM read scope, regardless of tab order or foreground.
            candidates = []
            has_chat = False
            for page in pages:
                url = getattr(page, "url", None)
                if type(url) is str and _CHAT.fullmatch(url.rstrip("/")) is not None:
                    has_chat = True
                    if url == commitment.chat_url:
                        candidates.append(page)
            if not candidates:
                return ("TEST_CHAT_ROUTE_MISMATCH" if has_chat
                        else "CHAT_A_CANDIDATE_NOT_FOUND")
            if len(candidates) > 1:
                return "MULTIPLE_CHAT_CANDIDATES"
            page = candidates[0]
            if page.url != commitment.chat_url:
                return "TEST_CHAT_ROUTE_MISMATCH"
            guard = page.evaluate(_CHAT_A_READ_ONLY_SURFACE)
            if page.url != commitment.chat_url:
                return "TEST_CHAT_ROUTE_MISMATCH"
            if guard != "CANDIDATE_READY":
                return "DRAFT_PRESENT" if guard == "DRAFT_PRESENT" else "SURFACE_UNPROVEN"
            observed = page.evaluate(
                _WH03_COMMITTED_SIGNAL_DOM, {"digest": commitment.marker_digest})
            if page.url != commitment.chat_url:
                return "TEST_CHAT_ROUTE_MISMATCH"
            if observed in ("TEST_SIGNAL_NOT_FOUND", "TEST_SIGNAL_AMBIGUOUS",
                            "TEST_SIGNAL_SCOPE_UNPROVEN",
                            "TEST_SIGNAL_MATCH_UNATTESTED"):
                return observed
            return "TEST_SIGNAL_SCOPE_UNPROVEN"
    except Exception:
        # Browser exception messages might include private paths/chat URLs.
        return "CDP_READ_UNAVAILABLE"



def _exact_turn_rejection(result: object, *, phase: cdp_turn.AttestationPhase,
                          statuses: tuple[cdp_turn.GateStatus, ...]) -> bool:
    return (type(result) is cdp_turn.GateResult and result.phase is phase
            and type(result.status) is cdp_turn.GateStatus and result.status in statuses
            and type(result.code) is cdp_turn.GateCode)


def pre_send_authenticated_wake(
        request: cdp_turn.WakeRequest, evidence: cdp_turn.TurnEvidence, *, now: int,
        browser_candidate: cdp_turn.BrowserObservation | None = None,
) -> cdp_turn.GateResult:
    """Source-only rejection bridge, with no browser or native provider effects.

    Forward the exact immutable request/bytes and evidence to their owner.
    An optional read-only candidate is an additional veto, never a replacement
    for missing evidence or native authentication. No callback, key, signature,
    DOM observation or caller flag can enroll the unavailable private provider.
    This gate cannot stage, click, reserve or call the legacy send_wake path.
    """
    phase = cdp_turn.AttestationPhase.PRE_SEND
    statuses = (cdp_turn.GateStatus.HOLD, cdp_turn.GateStatus.UNAVAILABLE)
    invalid = cdp_turn.GateResult(phase, cdp_turn.GateStatus.HOLD,
                                  cdp_turn.GateCode.INVALID_EVIDENCE)
    result = cdp_turn.pre_send(request, evidence, now=now)
    if not _exact_turn_rejection(result, phase=phase, statuses=statuses):
        return invalid
    if result.status is cdp_turn.GateStatus.HOLD or browser_candidate is None:
        return result
    # Only otherwise consistent claims reach the additional candidate check.
    # It cannot repair/upgrade the original evidence, and remains untrusted.
    if type(evidence) is not cdp_turn.TurnEvidence:
        return invalid
    result = cdp_turn.pre_send(
        request, replace(evidence, observation=browser_candidate), now=now)
    return result if _exact_turn_rejection(result, phase=phase, statuses=statuses) else invalid


def diagnose_authenticated_wake(
        request: cdp_turn.WakeRequest, evidence: cdp_turn.TurnEvidence, *,
        outcome: cdp_turn.SendOutcome, now: int,
        user_turn: cdp_turn.ChatGPTUserTurnRef | None = None,
) -> cdp_turn.GateResult:
    """Bounded post-effect diagnostic only; never perform or replay a Send.

    A reported/ambiguous click or timeout stays UNKNOWN_EFFECT even for invalid
    claims. A DOM/UI user bubble or native-looking caller reference is never
    returned as an authenticated ChatGPT server USER-turn receipt.
    """
    phase = cdp_turn.AttestationPhase.POST_SEND
    status = (cdp_turn.GateStatus.HOLD if outcome is cdp_turn.SendOutcome.NOT_ATTEMPTED
              else cdp_turn.GateStatus.UNKNOWN_EFFECT)
    result = cdp_turn.post_send(request, evidence, outcome=outcome, user_turn=user_turn, now=now)
    if _exact_turn_rejection(result, phase=phase, statuses=(status,)):
        return result
    code = (cdp_turn.GateCode.SEND_NOT_ATTEMPTED if outcome is cdp_turn.SendOutcome.NOT_ATTEMPTED
            else cdp_turn.GateCode.INVALID_SEND_OUTCOME_NO_REPLAY)
    return cdp_turn.GateResult(phase, status, code)


@dataclass(frozen=True, repr=False)
class ProjectAssistantObservation:
    """Owner-local bounded observation of a single correlated Project assistant JSON reply.

    Minted only by LocalChromeDoorbellAdapter after exact-page user-turn
    correlation, completion/no-stream/no-error verification, strict JSON
    parsing, and stable repeat read. Never claims private authentication.
    """
    request_sha256: str
    reservation_id: str
    decision: Literal["APPROVE_DIRECTIVE", "REVISE", "HOLD", "STOP"] | None
    rationale: str | None
    assistant_bytes: bytes
    assistant_sha256: str
    document: str
    chat_url: str | None
    turn_ref: str
    _token: object = field(default=None, repr=False, compare=False)
    kind: Literal["PULSE_REVIEW", "A10_RESEARCH"] = "PULSE_REVIEW"
    research_result: dict | None = None

    @property
    def verified_by_doorbell(self) -> bool:
        return self._token is _ASSISTANT_OBSERVATION_TOKEN


@dataclass(frozen=True, repr=False)
class DotAssistantObservation(ProjectAssistantObservation):
    """Owner-local bounded observation of a single correlated Mark D Dot A10 JSON reply.

    Separately typed from ProjectAssistantObservation so Project validators
    never accept Dot evidence and Dot validators never accept Project
    evidence. Never claims live private server authentication or proves
    unverified deployed Dot markup outside observed DOM attributes.
    """
    dot_target_sha256: str = ""
    observed_document: str = ""
    assistant_turn_ref: str = ""
    direct_reply: bool = False
    reply_to_turn_ref: str | None = None
    author_evidence: str = ""
    recovered_by_turn_ref: bool = False


@dataclass(frozen=True, repr=False)
class DotTrainingOutcomeWitness:
    """Local Dot provenance only, not server attestation or grade authority."""

    expected: TrainingDotReturn
    outcome: TrainingDotOutcome
    assistant_bytes: bytes
    assistant_sha256: str
    payload_sha256: str
    dot_target_sha256: str
    account_id: str | None
    document: str
    turn_ref: str
    assistant_turn_ref: str
    direct_reply: bool
    reply_to_turn_ref: str | None
    training_room_scope: "TrainingRoomTurnScope | None" = None
    @property
    def verified_by_doorbell(self) -> bool:
        # Exact process-local object, not a serializable credential. A new
        # CDP read is necessary after restart; copying fields grants nothing.
        return _ISSUED_TRAINING_DOT_WITNESSES.get(id(self)) is self


@dataclass(frozen=True, repr=False)
class A03BrainDotObservation:
    """Process-local proof of one Mark D DOM response, not a server/model receipt."""

    expected: A03BrainDotReturn
    assistant_bytes: bytes
    assistant_sha256: str
    payload_sha256: str
    dot_target_sha256: str
    account_id: str | None
    document: str
    observed_document: str
    turn_ref: str
    assistant_turn_ref: str
    direct_reply: bool
    reply_to_turn_ref: str | None
    recovered_by_turn_ref: bool
    room_anchor_sha256: str | None = None

    @property
    def verified_by_doorbell(self) -> bool:
        return _ISSUED_A03_BRAIN_DOT_OBSERVATIONS.get(id(self)) is self


@dataclass(frozen=True, repr=False)
class A03OwnerRoomWitness:
    """Private room evidence only; never a login identity or Send grant.

    The protected caller supplies the independently authenticated original
    owner USER reference/text and verifies the real Run commitment. A copy
    of these fields is not process-local witnessed evidence.
    """

    target_sha256: str
    document_sha256: str
    native_run_sha256: str
    source_sha: str
    owner_user_ref: str
    owner_body_sha256: str

    def __post_init__(self) -> None:
        if (not all(type(value) is str and re.fullmatch(r"[0-9a-f]{64}", value)
                    for value in (self.target_sha256, self.document_sha256,
                                  self.native_run_sha256, self.owner_body_sha256))
                or type(self.source_sha) is not str or re.fullmatch(r"[0-9a-f]{40}", self.source_sha) is None
                or type(self.owner_user_ref) is not str
                or re.fullmatch(r"Sentinel_[a-f0-9]{32}", self.owner_user_ref) is None):
            raise ValueError("A03_BRAIN_OWNER_ROOM_UNPROVEN")

    @property
    def commitment(self) -> str:
        return hashlib.sha256(json.dumps([
            "a03-owner-room-witness.v1", self.target_sha256, self.document_sha256,
            self.native_run_sha256, self.source_sha, self.owner_user_ref, self.owner_body_sha256,
        ], separators=(",", ":"), ensure_ascii=True).encode("ascii")).hexdigest()

    @property
    def verified_by_doorbell(self) -> bool:
        return _ISSUED_A03_OWNER_ROOM_WITNESSES.get(id(self)) is self


@dataclass(frozen=True, repr=False)
class A03OwnerRoomAnchor:
    """Stored private room identity, distinct from an account or Send authority.

    A protected owner policy must establish the anchor from an authenticated
    owner grant and real native enrollment witness. Reconstructing these
    fields alone does not prove that the protected policy authorized Send.
    Each owned destination document requires a fresh witnessed observation.
    """

    target_sha256: str
    owner_user_ref: str
    owner_body_sha256: str
    enrollment_witness_sha256: str

    def __post_init__(self) -> None:
        if (self.target_sha256 != _OWNER_DOT_URL_SHA256
                or not all(type(v) is str and re.fullmatch(r"[0-9a-f]{64}", v)
                           for v in (self.target_sha256, self.owner_body_sha256, self.enrollment_witness_sha256))
                or type(self.owner_user_ref) is not str
                or re.fullmatch(r"Sentinel_[a-f0-9]{32}", self.owner_user_ref) is None):
            raise ValueError("A03_BRAIN_OWNER_ROOM_UNPROVEN")

    @classmethod
    def from_witness(cls, observed: A03OwnerRoomWitness, *, native_run_sha256: str,
                     source_sha: str, document_sha256: str) -> "A03OwnerRoomAnchor":
        if (type(observed) is not A03OwnerRoomWitness or not observed.verified_by_doorbell
                or (observed.native_run_sha256, observed.source_sha, observed.document_sha256)
                != (native_run_sha256, source_sha, document_sha256)):
            raise ValueError("A03_BRAIN_OWNER_ROOM_UNPROVEN")
        return cls(observed.target_sha256, observed.owner_user_ref, observed.owner_body_sha256,
                   observed.commitment)

    @property
    def commitment(self) -> str:
        return hashlib.sha256(json.dumps([
            "a03-owner-room-anchor.v1", self.target_sha256, self.owner_user_ref,
            self.owner_body_sha256, self.enrollment_witness_sha256,
        ], separators=(",", ":"), ensure_ascii=True).encode("ascii")).hexdigest()

    def matches(self, observed: A03OwnerRoomWitness, *, native_run_sha256: str,
                source_sha: str, document_sha256: str) -> bool:
        """Require the same original USER and fresh exact current native scope."""
        return (type(observed) is A03OwnerRoomWitness and observed.verified_by_doorbell
                and (observed.target_sha256, observed.owner_user_ref, observed.owner_body_sha256,
                     observed.native_run_sha256, observed.source_sha, observed.document_sha256)
                == (self.target_sha256, self.owner_user_ref, self.owner_body_sha256,
                    native_run_sha256, source_sha, document_sha256))


@dataclass(frozen=True, repr=False)
class A03RoomTurnScope:
    """Current protected native Run scope, never provided by a Wake envelope."""
    anchor: A03OwnerRoomAnchor
    native_run_sha256: str
    source_sha: str

    def __post_init__(self):
        if (type(self.anchor) is not A03OwnerRoomAnchor
                or type(self.native_run_sha256) is not str
                or re.fullmatch(r"[0-9a-f]{64}", self.native_run_sha256) is None
                or type(self.source_sha) is not str or re.fullmatch(r"[0-9a-f]{40}", self.source_sha) is None):
            raise ValueError("A03_BRAIN_OWNER_ROOM_UNPROVEN")


@dataclass(frozen=True, repr=False)
class TrainingRoomTurnScope:
    """Protected HT-only native room evidence inputs; not a Send grant."""
    anchor: A03OwnerRoomAnchor
    native_run_sha256: str
    source_sha: str

    def __post_init__(self):
        if (type(self.anchor) is not A03OwnerRoomAnchor
                or type(self.native_run_sha256) is not str
                or re.fullmatch(r"[0-9a-f]{64}", self.native_run_sha256) is None
                or type(self.source_sha) is not str or re.fullmatch(r"[0-9a-f]{40}", self.source_sha) is None):
            raise ValueError("TRAINING_DOT_REQUEST_INVALID")


@dataclass(frozen=True, repr=False)
class LocalUISendResult:
    code: str
    staged: bool = False  # Project delivery sets this once Send may have been invoked.
    turn_ref: str | None = None
    chat_url: str | None = None
    assistant_decision: ProjectAssistantObservation | None = None
    assistant_research: ProjectAssistantObservation | None = None
    dot_target_sha256: str | None = None
    document: str | None = None
    assistant_training: DotTrainingOutcomeWitness | None = None
    assistant_a03_brain: A03BrainDotObservation | None = None


@dataclass(frozen=True, repr=False)
class LocalUISurface:
    document: str
    clock: float
    prior_refs: tuple[str, ...]


@dataclass(frozen=True, repr=False)
class _FreshProjectTab:
    context_id: str
    target_id: str
    document: str | None = None
    page: object | None = None
    expected_url: str | None = None


@dataclass(frozen=True, repr=False)
class ProjectSelection:
    project_id: str
    account_id: str | None = None
    chat_route_alias: str | None = None

    def __post_init__(self) -> None:
        if (type(self.project_id) is not str or not re.fullmatch(r"g-p-[A-Za-z0-9_-]{1,128}", self.project_id)
                or (self.account_id is not None and (
                    type(self.account_id) is not str or not re.fullmatch(r"[A-Za-z0-9_.:@-]{1,256}", self.account_id)))
                or (self.chat_route_alias is not None and (
                    type(self.chat_route_alias) is not str or not re.fullmatch(
                        re.escape(self.project_id) + r"-[a-z0-9]+(?:-[a-z0-9]+)*", self.chat_route_alias)
                    or len(self.chat_route_alias) > 256))):
            raise ValueError("PROJECT_SELECTION_INVALID")

    def identity(self) -> dict[str, str]:
        fields = {"project_id": self.project_id}
        if self.account_id is not None:
            fields["account_id"] = self.account_id
        return fields

    def page_witness(self) -> dict[str, str | bool]:
        if self.account_id is None:
            if self.direct_project:
                return {"projectHome": self.project_url, "directProject": True}
            return {"projectHome": self.project_url}
        return {"account_id": self.account_id}

    @property
    def direct_project(self) -> bool:
        return self.project_id == _OWNER_PROJECT_ID and self.account_id is None

    @property
    def project_url(self) -> str:
        return f"https://chatgpt.com/g/{self.project_id}/project"

    def chat_id(self, url: str | None) -> str | None:
        match = _CHAT.fullmatch(url) if type(url) is str else None
        if match is not None:
            route, segment = url.split("/")[3:5]
            if route == "g" and segment in (self.project_id, self.chat_route_alias):
                return match[1]
        return None

    def reserved_chat_id(self, url: str | None) -> str | None:
        if not self.direct_project:
            return self.chat_id(url)
        match = _CHAT.fullmatch(url) if type(url) is str else None
        if match and url.split("/")[3] == "g" and url.split("/")[4] in (
                self.project_id, self.project_id + "-ai-commerce"):
            return match[1]
        return None

    def _alias_candidate(self, url: str) -> str | None:
        """Return a syntactic candidate. Callers still need exact conversation evidence."""
        match = _CHAT.fullmatch(url) if type(url) is str else None
        if match is not None:
            route, segment = url.split("/")[3:5]
            if route == "g" and len(segment) <= 256 and re.fullmatch(
                    re.escape(self.project_id) + r"-[a-z0-9]+(?:-[a-z0-9]+)*", segment):
                return match[1]
        return None


def _local_project_turn_ref(document: str, canonical_chat: str | None, payload_sha256: str) -> str:
    """Commit to local UI evidence only, without assigning a server turn ID."""
    fields = (("ai-commerce:project-local-ui-payload-turn:v1", document, payload_sha256) if canonical_chat is None
              else ("ai-commerce:project-local-ui-turn:v1", document, canonical_chat, payload_sha256))
    evidence = "\0".join(fields)
    return _LOCAL_UI_REF_PREFIX + hashlib.sha256(evidence.encode("ascii")).hexdigest()[:56]


def _validate_dot_target_url(url: object, *, expected_sha256: str | None = None) -> str:
    """Validate an exact bounded Dot URL against the pinned UTF-8 SHA-256."""
    expected = _OWNER_DOT_URL_SHA256 if expected_sha256 is None else expected_sha256
    if type(expected) is not str or re.fullmatch(r"[0-9a-f]{64}", expected) is None:
        raise ValueError("DOT_TARGET_INVALID")
    if type(url) is not str or not url.isascii() or _DOT_URL.fullmatch(url) is None:
        raise ValueError("DOT_TARGET_INVALID")
    actual = hashlib.sha256(url.encode("utf-8")).hexdigest()
    if actual != expected:
        raise ValueError("DOT_TARGET_DIGEST_MISMATCH")
    return actual


def _parse_dot_final_sample(raw, *, prior_refs, user_ref_pin, response_prefix, reply_binding,
                            training_return=None, a03_brain_return=None):
    """Shared parsing of an exact native DOM sample; this alone grants no provenance."""
    is_training = training_return is not None
    is_a03_brain = a03_brain_return is not None
    expected_req_sha, expected_res_id = reply_binding

    def valid_dot_ref(ref):
        return (type(ref) is str and _UI_TURN_REF.fullmatch(ref) is not None
                and _LOCAL_UI_TURN_REF.fullmatch(ref) is None and ref not in prior_refs)

    if type(raw) is not dict or type(raw.get("status")) is not str:
        return "PENDING", f"{response_prefix}_RESPONSE_PENDING", None
    status = raw["status"]
    raw_user_ref = raw.get("userRef")
    seen_user_ref = (
        raw_user_ref
        if valid_dot_ref(raw_user_ref) and (user_ref_pin is None or raw_user_ref == user_ref_pin)
        else None
    )
    if status in ("STREAMING", "NO_ASSISTANT_TURN"):
        return "PENDING", f"{response_prefix}_RESPONSE_PENDING", seen_user_ref
    if status == "PINNED_USER_NOT_MOUNTED" and is_training and user_ref_pin is not None:
        return "PENDING", "TRAINING_DOT_USER_NOT_MOUNTED", None
    if status == "NO_USER_TURN":
        return "TERMINAL", "PROJECT_USER_TURN_UNVERIFIED", None
    if status == "AMBIGUOUS_USER_TURN":
        return "TERMINAL", "PROJECT_SERVER_ASSOCIATION_AMBIGUOUS", None
    if status == "HISTORY_REORDERED":
        return "TERMINAL", f"{response_prefix}_HISTORY_REORDERED", seen_user_ref
    if status == "RESPONSE_ERROR":
        return "TERMINAL", f"{response_prefix}_RESPONSE_ERROR", seen_user_ref
    if status == "AMBIGUOUS_ASSISTANT_TURN":
        return "TERMINAL", f"{response_prefix}_RESPONSE_CONFLICT", seen_user_ref
    if status == "RESPONSE_TOO_LARGE":
        return "TERMINAL", f"{response_prefix}_RESPONSE_TOO_LARGE", seen_user_ref
    if status == "RESPONSE_INVALID":
        return "TERMINAL", f"{response_prefix}_RESPONSE_INVALID", seen_user_ref
    if status == "AUTHOR_UNVERIFIED":
        return "TERMINAL", f"{response_prefix}_AUTHOR_UNVERIFIED", seen_user_ref
    if status == "REPLY_UNBOUND":
        return "TERMINAL", f"{response_prefix}_REPLY_UNBOUND", seen_user_ref
    if status == "FINALITY_UNVERIFIED":
        return "TERMINAL", f"{response_prefix}_FINALITY_UNVERIFIED", seen_user_ref
    if status == "INTERVENING_USER_TURN":
        return "TERMINAL", f"{response_prefix}_INTERVENING_USER_TURN", seen_user_ref
    if status in ("TARGET_PAGE_CHANGED", "ACCOUNT_UNPROVEN", "PROJECT_AUTH_SURFACE"):
        return "TERMINAL", status, seen_user_ref
    if status != "COMPLETE":
        return "TERMINAL", "PROJECT_SURFACE_UNVERIFIED", seen_user_ref
    asst_ref = raw.get("assistantRef")
    direct_reply = raw.get("directReply")
    reply_to_ref = raw.get("replyToRef")
    author_ev = raw.get("authorEvidence")
    if (seen_user_ref is None
            or not valid_dot_ref(asst_ref)
            or asst_ref == seen_user_ref
            or type(direct_reply) is not bool
            or (reply_to_ref != seen_user_ref if direct_reply else reply_to_ref is not None)
            or author_ev != "DOT_MESSAGE_MARKED"):
        return "TERMINAL", f"{response_prefix}_RESPONSE_UNPROVEN", seen_user_ref
    try:
        if is_training:
            parsed_result, raw_bytes, raw_sha = _parse_training_dot_outcome(
                raw.get("text"), training_return,
            )
        elif is_a03_brain:
            parsed_result, raw_bytes, raw_sha = _parse_a03_brain_dot_envelope(
                raw.get("text"), a03_brain_return,
            )
        else:
            parsed_result, raw_bytes, raw_sha = parse_a10_research_assistant_response(
                raw.get("text"),
                expected_request_sha256=expected_req_sha,
                expected_reservation_id=expected_res_id,
            )
    except ValueError as exc:
        return "TERMINAL", str(exc), seen_user_ref
    return "COMPLETE", (
        seen_user_ref, asst_ref, direct_reply, reply_to_ref, author_ev,
        parsed_result, raw_bytes, raw_sha,
    ), seen_user_ref


def _issue_dot_final_observation(detail1, detail2, *, reply_binding, reserved_payload_sha256,
                                 dot_sha256, account_id, document, obs_doc,
                                 recovered_by_turn_ref, success_code, possible_send,
                                 a03_brain_return=None, room_anchor_sha256=None):
    """Internal issuer; callers must prove native identity and two stable exact samples."""
    if detail1 != detail2:
        raise ValueError("PROJECT_SURFACE_UNVERIFIED")
    u_ref1, a_ref1, direct1, reply_to1, author1, parsed1, raw_bytes1, raw_sha1 = detail1
    expected_req_sha, expected_res_id = reply_binding
    is_a03_brain = a03_brain_return is not None
    if is_a03_brain:
        observation = A03BrainDotObservation(
            a03_brain_return, raw_bytes1, raw_sha1, reserved_payload_sha256,
            dot_sha256, account_id, document, obs_doc, u_ref1, a_ref1,
            direct1, reply_to1, recovered_by_turn_ref,
            room_anchor_sha256,
        )
        _ISSUED_A03_BRAIN_DOT_OBSERVATIONS[id(observation)] = observation
        return LocalUISendResult(
            success_code, turn_ref=u_ref1, dot_target_sha256=dot_sha256,
            document=document, assistant_a03_brain=observation,
        )
    obs = DotAssistantObservation(
        request_sha256=expected_req_sha,
        reservation_id=expected_res_id,
        decision=None,
        rationale=None,
        assistant_bytes=raw_bytes1,
        assistant_sha256=raw_sha1,
        document=document,
        chat_url=None,
        turn_ref=u_ref1,
        _token=_ASSISTANT_OBSERVATION_TOKEN,
        kind="A10_RESEARCH",
        research_result=parsed1,
        dot_target_sha256=dot_sha256,
        observed_document=obs_doc,
        assistant_turn_ref=a_ref1,
        direct_reply=direct1,
        reply_to_turn_ref=reply_to1,
        author_evidence=author1,
        recovered_by_turn_ref=recovered_by_turn_ref,
    )
    return LocalUISendResult(
        success_code,
        staged=possible_send,
        turn_ref=u_ref1,
        chat_url=None,
        assistant_research=obs,
        dot_target_sha256=dot_sha256,
        document=document,
    )


class LocalChromeDoorbellAdapter:
    """UI-only exact-chat doorbell, explicitly opt-in, without semantic authority."""

    def __init__(self, *, repository: str = "trung-via/ai-commerce",
                 allow_submit: bool = False,
                 inventory: BrowserInventory | None = None,
                 preload_exact_chat: bool = False,
                 send_only: bool = False,
                 fixed_check_test: bool = False):
        if (type(fixed_check_test) is not bool or
                (fixed_check_test and
                 (send_only is not True or repository != "trung-via/ai-commerce"))):
            raise ValueError("DOORBELL_TEST_SCOPE_INVALID")
        if not isinstance(repository, str) or not _REPOSITORY.fullmatch(repository):
            raise ValueError("DOORBELL_REPOSITORY_INVALID")
        self.repository = repository
        self.allow_submit = allow_submit is True
        self.inventory = inventory or _PlaywrightInventory()
        self.preload_exact_chat = preload_exact_chat is True
        self.send_only = send_only is True
        # Only an explicitly configured trusted operator may select this mode.
        self.fixed_check_test = fixed_check_test is True

    def send_wake(self, *, binding: ResolvedBinding,
                  message: str, event_id: str) -> WakeReceipt:
        # The D2-provided status summary is not semantic authority. Submit only
        # an independently constructed, minimal selector-only doorbell.
        def receipt(status: str, code: str) -> WakeReceipt:
            safe_route = binding.route_id if type(binding) is ResolvedBinding else "UNKNOWN"
            safe_generation = binding.generation if type(binding) is ResolvedBinding else 0
            return WakeReceipt(event_id=event_id, route_id=safe_route,
                               generation=safe_generation,
                               delivery_status=status, error_code=code)

        if (type(binding) is not ResolvedBinding or
                not isinstance(binding.chat_url, str) or not _CHAT.fullmatch(binding.chat_url) or
                not _endpoint(binding.cdp_endpoint) or
                not isinstance(event_id, str) or not _EVENT.fullmatch(event_id)):
            return receipt("UNSUPPORTED", "CHAT_URL_INVALID")
        if not self.allow_submit:
            return receipt("UNSUPPORTED", "CDP_PROBE_DISABLED")
        # D2's verified origin/consent and durable UNKNOWN precede this adapter.
        # The new pre-Wake navigation never acts as a Send authorization.
        if self.preload_exact_chat:
            code = (self.inventory.preload(binding) if
                    callable(getattr(self.inventory, "preload", None))
                    else "PRELOAD_UNAVAILABLE")
            if code not in ("EXACT_CHAT_PRESENT", "EXACT_CHAT_OPENED"):
                return receipt("UNSUPPORTED", code)
        doorbell = _doorbell_text(event_id, self.repository,
                                  send_only=self.send_only,
                                  fixed_check_test=self.fixed_check_test)
        outcome = self._send_ui(binding, doorbell)
        status = "UNKNOWN" if outcome.staged else "UNSUPPORTED"
        return receipt(status, outcome.code)

    def send_registered_ui(self, *, binding: ResolvedBinding, event_id: str,
                           marker_digest: str | None,
                           revalidate: Callable[[], None],
                           before_stage: Callable[[str, list[str]], None],
                           account_id: str | None = None,
                           standby_refs: tuple[str, ...] | None = None) -> LocalUISendResult:
        """Deliver on the owner's supervisor reservation with local UI evidence only."""
        return self._registered_ui(binding, event_id, marker_digest, revalidate,
                                   before_stage=before_stage, account_id=account_id,
                                   standby_refs=standby_refs)

    def observe_registered_ui(self, *, binding: ResolvedBinding, event_id: str,
                              marker_digest: str | None, revalidate: Callable[[], None],
                              excluded_refs: list[str], document: str | None = None,
                              account_id: str | None = None) -> LocalUISendResult:
        """Look once for an existing UI turn on the current exact-chat document."""
        if type(excluded_refs) is not list:
            return LocalUISendResult("EXISTING_USER_TURN_UNPROVEN")
        return self._registered_ui(binding, event_id, marker_digest, revalidate,
                                   excluded_refs=excluded_refs, document=document, account_id=account_id)

    def inspect_registered_ui(self, *, binding: ResolvedBinding, event_id: str,
                              marker_digest: str | None, revalidate: Callable[[], None],
                              capture: Callable[[LocalUISurface], None],
                              account_id: str | None = None) -> LocalUISendResult:
        """Read the same guarded composer and collect its pre-mutation witness."""
        return self._registered_ui(binding, event_id, marker_digest, revalidate,
                                   capture=capture, account_id=account_id)

    def project_decision_ui(self, *, binding: ResolvedBinding, selection: ProjectSelection, message: str,
                            revalidate: Callable[[], None], capture: Callable[[LocalUISurface], None] | None = None,
                            before_open: Callable[[], None] | None = None,
                            before_stage: Callable[[], None] | None = None, resume_draft: bool = False,
                            before_send: Callable[[], None] | None = None,
                            document: str | None = None, observe: bool = False,
                            known_url: str | None = None, prior_refs: tuple[str, ...] = (),
                            unavailable_documents: frozenset[str] = frozenset(),
                            reserved_payload_sha256: str | None = None,
                            note_step: Callable[[str], None] | None = None,
                            revalidate_connected: Callable[[], None] | None = None,
                            native_send: bool = False,
                            pulse_return: tuple[str, str] | None = None,
                            a10_research_return: tuple[str, str] | None = None,
                            _fresh_tab: Callable[[_FreshProjectTab], None] | None = None,
                            _attached_browser=None,
                            _owned_click: tuple[_FreshProjectTab, Callable[[float | None], None]] | None = None,
                            ) -> LocalUISendResult:
        """Bind New Chat at its Project surface and observe the exact USER turn after Send."""
        if (type(binding) is not ResolvedBinding or type(selection) is not ProjectSelection
                or binding.cdp_endpoint != "http://127.0.0.1:9444" or binding.chat_url != selection.project_url
                or not _is_windows()):
            return LocalUISendResult("PROJECT_TARGET_UNVERIFIED")
        if (type(message) is not str or not message.isascii() or len(message) > 8192
                or not message.startswith("[AI COMMERCE PROJECT DECISION WAKE]\n")
                or sum((capture is not None, before_send is not None, observe)) != 1
                or (capture is None and document is None)
                or (before_open is not None and (capture is None or document is not None or not self.allow_submit))
                or (before_stage is not None and before_send is None)
                or (native_send and before_send is not None and before_stage is None)
                or (before_send is not None and not self.allow_submit)):
            return LocalUISendResult("PROJECT_DOORBELL_INVALID")
        if pulse_return is not None and a10_research_return is not None:
            return LocalUISendResult("PROJECT_DOORBELL_INVALID")
        assistant_return = pulse_return if pulse_return is not None else a10_research_return
        is_a10_research = a10_research_return is not None
        if assistant_return is not None:
            if (type(assistant_return) is not tuple or len(assistant_return) != 2
                    or not all(type(v) is str and re.fullmatch(r"[0-9a-f]{64}", v) is not None for v in assistant_return)
                    or capture is not None):
                return LocalUISendResult("PROJECT_DOORBELL_INVALID")
        if is_a10_research and (binding.route_id != "decision-project"
                                or type(binding.generation) is not int or binding.generation <= 0):
            return LocalUISendResult("PROJECT_TARGET_UNVERIFIED")
        reserved_new_chat = selection.direct_project and reserved_payload_sha256 is not None
        if reserved_new_chat and (prior_refs or reserved_payload_sha256 != hashlib.sha256(
                message.encode("ascii")).hexdigest()):
            return LocalUISendResult("PROJECT_PAYLOAD_CHANGED")
        chat_id_for = selection.reserved_chat_id if reserved_new_chat else selection.chat_id
        if known_url is not None and (not observe or chat_id_for(known_url) is None):
            return LocalUISendResult("PROJECT_DOORBELL_INVALID")
        # A valid before_open already implies capture with no pinned document.
        can_recover = (selection.direct_project and before_open is not None
                       and not resume_draft and not observe and before_send is None)
        direct_fresh_capture = can_recover and native_send and reserved_new_chat
        direct_fresh_surface = (
            selection.direct_project and native_send and reserved_new_chat
            and not observe and not resume_draft
            and (direct_fresh_capture or (before_send is not None and before_stage is not None
                                          and document is not None and capture is None
                                          and _attached_browser is not None and _owned_click is not None))
        )
        if assistant_return is not None and not observe and not direct_fresh_surface:
            return LocalUISendResult("PROJECT_DOORBELL_INVALID")
        start_url = selection.project_url
        args = {**_ARGS, "url": start_url, "text": message, **selection.page_witness(),
                "project": True, "standbyRefs": [], "priorRefs": list(prior_refs),
                "reservedNewChat": reserved_new_chat, "nativeProjectSend": native_send}
        if direct_fresh_surface:
            args["directFreshSurface"] = True
        possible_send = False
        # Callers can retain the native listener proof across this connection.
        # New connections, tab creation, navigation, staging and Send still
        # require the complete authority check at their respective boundaries.
        check_connected = revalidate_connected or revalidate

        def is_project_home_url(url: object) -> bool:
            if direct_fresh_surface:
                return type(url) is str and url in (start_url, start_url + "/")
            return url == start_url

        def record(step: str) -> None:
            if note_step is not None:
                note_step(step)

        try:
            if _attached_browser is None:
                revalidate()
                record("T02_CDP_CONNECT_BEGIN")
            else:
                check_connected()
            connection = (nullcontext(_attached_browser) if _attached_browser is not None
                          else self.inventory._browser(binding.cdp_endpoint))
            with connection as browser:
                if _attached_browser is None:
                    record("T02_CDP_CONNECTED")
                if len(browser.contexts) != 1:
                    return LocalUISendResult("EXACT_CHAT_CONTEXT_AMBIGUOUS")
                context = browser.contexts[0]
                fresh_page = None
                fresh_target = None
                pinned_page = (
                    _owned_click[0].page
                    if (_owned_click is not None and _attached_browser is browser
                        and direct_fresh_surface and not direct_fresh_capture)
                    else None
                )
                pinned_target = (
                    (_owned_click[0].context_id, _owned_click[0].target_id)
                    if pinned_page is not None else None
                )

                if _owned_click is not None and (pinned_page is None or _owned_click[0].document is None):
                    return LocalUISendResult("TARGET_PAGE_CHANGED")

                def post_send_page(page):
                    if browser.contexts != [context]:
                        raise ValueError("PROJECT_POST_SEND_CONTEXT_CHANGED")
                    if not any(candidate is page for candidate in context.pages):
                        raise ValueError("PROJECT_POST_SEND_PAGE_MISSING")

                def post_send_clock(page):
                    try:
                        clock = page.evaluate(_DOCUMENT_CLOCK)
                    except Exception as exc:
                        post_send_page(page)
                        raise ValueError("PROJECT_CDP_UNAVAILABLE") from exc
                    if type(clock) not in (float, int) or not 0 < clock < 2**53:
                        raise ValueError("PROJECT_POST_SEND_CLOCK_UNPROVEN")
                    return clock

                def pinned_native_witness(page):
                    post_send_page(page)
                    clock = post_send_clock(page)
                    try:
                        commitment, target_url = self._surface_identity(context, page, clock, post_send=True)
                    except ValueError:
                        post_send_page(page)
                        raise
                    post_send_page(page)
                    if commitment != document:
                        raise ValueError("PROJECT_POST_SEND_DOCUMENT_CHANGED")
                    if assistant_return is not None:
                        for route in (target_url, page.url):
                            if not is_project_home_url(route) and chat_id_for(route) is None:
                                raise ValueError("PROJECT_POST_SEND_CONVERSATION_CHANGED")
                    return commitment, clock

                def witness(page, url, *, sent=False):
                    clock = page.evaluate(_DOCUMENT_CLOCK)
                    if type(clock) not in (float, int) or not 0 < clock < 2**53:
                        raise ValueError("TARGET_PAGE_CHANGED")
                    if not sent:
                        if direct_fresh_surface and url == start_url:
                            if (browser.contexts != [context]
                                    or not any(candidate is page for candidate in context.pages)
                                    or not is_project_home_url(page.url)):
                                raise ValueError("TARGET_PAGE_CHANGED")
                            ctx_id, tgt_id, tgt_url = self._cdp_target_info(context, page)
                            expected_target = (fresh_target if fresh_page is page else
                                               pinned_target if pinned_page is page else None)
                            if expected_target is not None and (ctx_id, tgt_id) != expected_target:
                                raise ValueError("TARGET_PAGE_CHANGED")
                            if pinned_page is page and is_a10_research and not is_project_home_url(tgt_url):
                                raise ValueError("EXACT_CHAT_CDP_TARGET_UNPROVEN")
                            commitment = hashlib.sha256(
                                f"{ctx_id}:{tgt_id}:{float(clock).hex()}".encode("ascii")
                            ).hexdigest()
                            if (not is_project_home_url(page.url) or browser.contexts != [context]
                                    or not any(candidate is page for candidate in context.pages)):
                                raise ValueError("TARGET_PAGE_CHANGED")
                            return commitment, clock
                        commitment = self._surface_commitment(context, page, clock, expected_url=url)
                        if page.url != url or browser.contexts != [context]:
                            raise ValueError("TARGET_PAGE_CHANGED")
                        return commitment, clock

                    commitment, target_url = self._surface_identity(context, page, clock)
                    current_url = page.url
                    if commitment != document or browser.contexts != [context] or page not in context.pages:
                        raise ValueError("TARGET_PAGE_CHANGED")
                    if target_url != url or current_url != url:
                        urls = (url, target_url, current_url)
                        if (all(type(sample) is str for sample in urls) and len(set(urls)) == 2
                                and start_url in urls and all(sample == start_url or chat_id_for(sample) is not None
                                                              for sample in urls)):
                            if (page.evaluate(_DOCUMENT_CLOCK) != clock or browser.contexts != [context]
                                    or page not in context.pages):
                                raise ValueError("TARGET_PAGE_CHANGED")
                            # This sample straddled the Project home/chat transition on the pinned document.
                            return None
                        raise ValueError("EXACT_CHAT_CDP_TARGET_UNPROVEN" if target_url != url else "TARGET_PAGE_CHANGED")
                    return commitment, clock

                def new_chat_candidates(only=None):
                    if only is not None:
                        if not any(candidate is only for candidate in context.pages):
                            return []
                        if not is_project_home_url(only.url):
                            return []
                        identity, clock = witness(only, start_url)
                        if identity not in unavailable_documents and (document is None or identity == document):
                            return [(only, identity, clock)]
                        return []
                    candidates = []
                    for candidate in context.pages:
                        if is_project_home_url(candidate.url):
                            identity, clock = witness(candidate, start_url)
                            if identity not in unavailable_documents and (document is None or identity == document):
                                candidates.append((candidate, identity, clock))
                    return candidates

                def sent_page_url(pages, sent_page):
                    url = next((url for page, url in pages if page is sent_page), None)
                    if browser.contexts != [context] or (url != start_url and chat_id_for(url) is None):
                        raise ValueError("TARGET_PAGE_CHANGED")
                    return url

                def correlate(sent_page):
                    revalidate()
                    if reserved_new_chat and native_send and sent_page is not None:
                        identity, clock = pinned_native_witness(sent_page)
                        read_args = {**args, "documentClock": clock, "pinnedNativeReadback": True}
                        read_args.pop("directFreshSurface", None)
                        ref = sent_page.evaluate(_EXISTING_USER_TURN, read_args)
                        if ref == "AMBIGUOUS PROJECT TURN":
                            raise ValueError("PROJECT_SERVER_ASSOCIATION_AMBIGUOUS")
                        if type(ref) is not str or (ref != _EXACT_BUBBLE_WITHOUT_REF and
                                                   (not _UI_TURN_REF.fullmatch(ref) or ref in prior_refs)):
                            return None, False
                        revalidate()
                        if pinned_native_witness(sent_page) != (identity, clock):
                            raise ValueError("PROJECT_POST_SEND_DOCUMENT_CHANGED")
                        if assistant_return is not None:
                            current_url = sent_page.url
                            chat_id = chat_id_for(current_url)
                            if chat_id is not None:
                                canonical = f"https://chatgpt.com/g/{selection.project_id}/c/{chat_id}"
                                if ref == _EXACT_BUBBLE_WITHOUT_REF:
                                    ref = _local_project_turn_ref(identity, canonical, reserved_payload_sha256)
                                return (sent_page, current_url, identity, canonical, ref), False
                        return (sent_page, None, identity, None, ref), False

                    pages = [(page, page.url) for page in context.pages]
                    pinned = None
                    if sent_page is not None:
                        sent_url = sent_page_url(pages, sent_page)
                        pinned = witness(sent_page, sent_url, sent=True)
                        if pinned is None:
                            return None, False
                    matches = []
                    unverified_alias = False
                    server_pages = [(page, url, chat_id) for page, url in pages
                                    if (chat_id := chat_id_for(url)) is not None]
                    # On the direct route, other slugs can contribute only competing evidence.
                    alias_pages = [(page, url, chat_id) for page, url in pages
                                   if (chat_id := selection._alias_candidate(url)) is not None
                                   and (chat_id_for(url) is None if reserved_new_chat else
                                        selection.chat_route_alias is None and known_url is None)]
                    if len(server_pages) + len(alias_pages) > 64:
                        raise ValueError("PROJECT_SERVER_ASSOCIATION_AMBIGUOUS")
                    for page, url, chat_id in alias_pages:
                        identity, clock = witness(page, url)
                        canonical = f"https://chatgpt.com/g/{selection.project_id}/c/{chat_id}"
                        read_args = {**args, "url": url, "documentClock": clock, "canonicalChatUrl": canonical}
                        if reserved_new_chat:
                            if page.evaluate(_PROJECT_COMPETING_TURN, read_args) is not False:
                                raise ValueError("PROJECT_SERVER_ASSOCIATION_AMBIGUOUS")
                        elif page.evaluate(_PROJECT_ALIAS_ASSOCIATION, {**read_args, "projectHome": start_url}) is True:
                            server_pages.append((page, url, chat_id))
                        elif identity == document:
                            ref = page.evaluate(_EXISTING_USER_TURN, read_args)
                            if ref == "AMBIGUOUS PROJECT TURN":
                                raise ValueError("PROJECT_SERVER_ASSOCIATION_AMBIGUOUS")
                            unverified_alias |= (type(ref) is str and _UI_TURN_REF.fullmatch(ref) is not None
                                                 and ref not in prior_refs and witness(page, url) == (identity, clock))
                    for page, url, chat_id in server_pages:
                        identity, clock = pinned if pinned is not None and page is sent_page else witness(page, url)
                        read_args = {**args, "url": url, "documentClock": clock,
                                     "canonicalChatUrl": f"https://chatgpt.com/g/{selection.project_id}/c/{chat_id}"}
                        known_matches = known_url is None or (
                            chat_id == chat_id_for(known_url) if reserved_new_chat else url == known_url)
                        if identity != document or not known_matches:
                            if (page.evaluate(_PROJECT_COMPETING_TURN, read_args) is not False or
                                    any(other is not page and other_id == chat_id
                                        for other, _, other_id in server_pages)):
                                raise ValueError("PROJECT_SERVER_ASSOCIATION_AMBIGUOUS")
                            continue
                        record("T09_SCOPED_URL")
                        ref = page.evaluate(_EXISTING_USER_TURN, read_args)
                        if ref == "AMBIGUOUS PROJECT TURN":
                            raise ValueError("PROJECT_SERVER_ASSOCIATION_AMBIGUOUS")
                        if reserved_new_chat and ref == _EXACT_BUBBLE_WITHOUT_REF:
                            ref = _local_project_turn_ref(identity, read_args["canonicalChatUrl"],
                                                          reserved_payload_sha256)
                        if type(ref) is str and _UI_TURN_REF.fullmatch(ref) and ref not in prior_refs:
                            proof = witness(page, url, sent=page is sent_page)
                            if proof is None:
                                return None, False
                            if proof != (identity, clock):
                                continue
                            if reserved_new_chat:
                                matches.append((page, url, identity, read_args["canonicalChatUrl"], ref))
                            elif selection.chat_id(url) is not None:
                                matches.append((page, url, identity, url, ref))
                            elif page.evaluate(_PROJECT_ALIAS_ASSOCIATION,
                                               {**read_args, "projectHome": start_url}) is True:
                                # Persist the proven canonical conversation. The observed slug
                                # is scoped to this document and grants no reusable route pin.
                                matches.append((page, url, identity, read_args["canonicalChatUrl"], ref))
                            else:
                                unverified_alias = True
                    if assistant_return is not None and observe and reserved_new_chat and known_url is None and not matches:
                        # Bounded read-only observe of a reserved assistant-return document still at project home.
                        for page, url in pages:
                            if url != start_url:
                                continue
                            identity, clock = witness(page, url)
                            if identity != document:
                                continue
                            read_args = {**args, "documentClock": clock, "pinnedNativeReadback": True}
                            ref = page.evaluate(_EXISTING_USER_TURN, read_args)
                            if ref == "AMBIGUOUS PROJECT TURN":
                                raise ValueError("PROJECT_SERVER_ASSOCIATION_AMBIGUOUS")
                            if ref == _EXACT_BUBBLE_WITHOUT_REF:
                                ref = _local_project_turn_ref(identity, None, reserved_payload_sha256)
                            if type(ref) is str and _UI_TURN_REF.fullmatch(ref) and ref not in prior_refs:
                                if witness(page, url) == (identity, clock):
                                    matches.append((page, None, identity, None, ref))
                    revalidate()
                    current_pages = [(page, page.url) for page in context.pages]
                    if sent_page is not None:
                        sent_page_url(current_pages, sent_page)
                    if pages != current_pages or browser.contexts != [context]:
                        return None, False
                    if len(matches) > 1:
                        raise ValueError("PROJECT_SERVER_ASSOCIATION_AMBIGUOUS")
                    return (matches[0] if matches else None), unverified_alias

                def observed_turn(code, result):
                    _, _, identity, chat_url, ref = result
                    if chat_url is None:
                        ref = _local_project_turn_ref(identity, None, reserved_payload_sha256)
                    record("T10_EXACT_USER")
                    return LocalUISendResult(code, staged=possible_send, chat_url=chat_url, turn_ref=ref)

                def sample_assistant_response(result, *, sent_page=None):
                    expected_req_sha, expected_res_id = assistant_return
                    prefix = "A10_RESEARCH_RESPONSE" if is_a10_research else "PULSE_RESPONSE"
                    p_page, p_url, p_identity, p_chat_url, _ = result
                    use_pinned = p_chat_url is None or (reserved_new_chat and native_send and p_page is sent_page)

                    def same_pinned_route():
                        return (is_project_home_url(p_page.url) if p_chat_url is None else p_page.url == p_url)

                    if use_pinned:
                        wit_id, wit_clock = pinned_native_witness(p_page)
                        if wit_id != p_identity:
                            raise ValueError("PROJECT_POST_SEND_DOCUMENT_CHANGED")
                        if not same_pinned_route():
                            return "PENDING", f"{prefix}_UNSTABLE"
                        read_args = {**args, "documentClock": wit_clock, "pinnedNativeReadback": True}
                    else:
                        proof = witness(p_page, p_url, sent=p_page is sent_page)
                        if proof is None:
                            return "PENDING", f"{prefix}_PENDING"
                        wit_id, wit_clock = proof
                        if wit_id != p_identity:
                            raise ValueError("TARGET_PAGE_CHANGED")
                        read_args = {**args, "url": p_url, "documentClock": wit_clock,
                                     "canonicalChatUrl": p_chat_url}
                    if is_a10_research:
                        read_args["assistantMaxChars"] = _A10_RESEARCH_RESPONSE_MAX_CHARS
                    raw = p_page.evaluate(_PROJECT_ASSISTANT_DECISION, read_args)
                    if type(raw) is not dict or type(raw.get("status")) is not str:
                        return "PENDING", f"{prefix}_PENDING"
                    status = raw["status"]
                    if status in ("STREAMING", "NO_ASSISTANT_TURN"):
                        return "PENDING", f"{prefix}_PENDING"
                    if status == "RESPONSE_ERROR":
                        return "TERMINAL", f"{prefix}_ERROR"
                    if status == "AMBIGUOUS_ASSISTANT_TURN":
                        return "TERMINAL", f"{prefix}_CONFLICT"
                    if status == "AMBIGUOUS_USER_TURN":
                        return "TERMINAL", "PROJECT_SERVER_ASSOCIATION_AMBIGUOUS"
                    if status == "RESPONSE_TOO_LARGE":
                        return "TERMINAL", f"{prefix}_TOO_LARGE"
                    if status != "COMPLETE":
                        return "PENDING", "PROJECT_USER_TURN_UNVERIFIED"
                    try:
                        if is_a10_research:
                            parsed = parse_a10_research_assistant_response(
                                raw.get("text"),
                                expected_request_sha256=expected_req_sha,
                                expected_reservation_id=expected_res_id,
                            )
                        else:
                            parsed = parse_pulse_assistant_response(
                                raw.get("text"),
                                expected_request_sha256=expected_req_sha,
                                expected_reservation_id=expected_res_id,
                            )
                    except ValueError as exc:
                        return "TERMINAL", str(exc)
                    revalidate()
                    if use_pinned:
                        if pinned_native_witness(p_page) != (wit_id, wit_clock):
                            raise ValueError("PROJECT_POST_SEND_DOCUMENT_CHANGED")
                        if not same_pinned_route():
                            return "PENDING", f"{prefix}_UNSTABLE"
                    else:
                        if witness(p_page, p_url, sent=p_page is sent_page) != (wit_id, wit_clock):
                            return "PENDING", f"{prefix}_UNSTABLE"
                    return "COMPLETE", parsed

                def observe_turn(code, *, wait, sent_page=None, click_deadline=None):
                    deadline = click_deadline
                    if deadline is None:
                        timeout = _PROJECT_USER_OBSERVE_SECONDS if selection.direct_project else 5
                        deadline = time.monotonic() + (timeout if wait else 0)
                    # Keep the last positive for contradictions across gaps. Proof
                    # always requires the fresh result and its exact confirmation.
                    observed = None
                    unverified_alias = False
                    previous = None
                    if assistant_return is not None:
                        expected_req_sha, expected_res_id = assistant_return
                        prefix = "A10_RESEARCH_RESPONSE" if is_a10_research else "PULSE_RESPONSE"
                        last_pending: tuple[str, str | None, str | None] | None = None
                        while True:
                            result, unverified_alias = correlate(sent_page)
                            if result is not None:
                                if observed is not None and observed != result:
                                    # Allow a direct-project sent page to transition cleanly from project home to its canonical chat URL on the same pinned document.
                                    same_doc_nav = (
                                        observed[0] is result[0]
                                        and observed[2] == result[2]
                                        and observed[3] is None
                                        and result[3] is not None
                                    )
                                    if not same_doc_nav:
                                        return LocalUISendResult("PROJECT_SERVER_ASSOCIATION_AMBIGUOUS", staged=possible_send)
                                observed = result
                                _, _, p_identity, p_chat_url, p_ref = result
                                final_ref = (p_ref if p_chat_url is not None
                                             else _local_project_turn_ref(p_identity, None, reserved_payload_sha256))
                                kind, detail = sample_assistant_response(result, sent_page=sent_page)
                                if kind == "TERMINAL":
                                    return LocalUISendResult(detail, staged=possible_send,
                                                             chat_url=p_chat_url, turn_ref=final_ref)
                                if kind == "COMPLETE":
                                    if wait:
                                        remaining = deadline - time.monotonic()
                                        if remaining <= 0:
                                            last_pending = (f"{prefix}_PENDING", p_chat_url, final_ref)
                                            break
                                        time.sleep(min(_PROJECT_POLL_SECONDS, remaining))
                                    confirmed, _ = correlate(sent_page)
                                    if confirmed != result:
                                        if confirmed is not None:
                                            same_doc_nav = (
                                                confirmed[0] is result[0]
                                                and confirmed[2] == result[2]
                                                and result[3] is None
                                                and confirmed[3] is not None
                                            )
                                            if not same_doc_nav:
                                                return LocalUISendResult("PROJECT_SERVER_ASSOCIATION_AMBIGUOUS",
                                                                         staged=possible_send)
                                        if not wait:
                                            return LocalUISendResult(f"{prefix}_UNSTABLE", staged=possible_send,
                                                                     chat_url=p_chat_url, turn_ref=final_ref)
                                        last_pending = (f"{prefix}_UNSTABLE", p_chat_url, final_ref)
                                    else:
                                        kind2, detail2 = sample_assistant_response(confirmed, sent_page=sent_page)
                                        if kind2 == "COMPLETE" and detail2 == detail:
                                            if is_a10_research:
                                                parsed_result, raw_bytes, raw_sha = detail
                                                obs = ProjectAssistantObservation(
                                                    request_sha256=expected_req_sha,
                                                    reservation_id=expected_res_id,
                                                    decision=None,
                                                    rationale=None,
                                                    assistant_bytes=raw_bytes,
                                                    assistant_sha256=raw_sha,
                                                    document=p_identity,
                                                    chat_url=p_chat_url,
                                                    turn_ref=final_ref,
                                                    _token=_ASSISTANT_OBSERVATION_TOKEN,
                                                    kind="A10_RESEARCH",
                                                    research_result=parsed_result,
                                                )
                                                record("T10_EXACT_USER")
                                                return LocalUISendResult(
                                                    code, staged=possible_send, chat_url=p_chat_url,
                                                    turn_ref=final_ref, assistant_research=obs,
                                                )
                                            decision_val, rationale_val, raw_bytes, raw_sha = detail
                                            obs = ProjectAssistantObservation(
                                                request_sha256=expected_req_sha,
                                                reservation_id=expected_res_id,
                                                decision=decision_val,
                                                rationale=rationale_val,
                                                assistant_bytes=raw_bytes,
                                                assistant_sha256=raw_sha,
                                                document=p_identity,
                                                chat_url=p_chat_url,
                                                turn_ref=final_ref,
                                                _token=_ASSISTANT_OBSERVATION_TOKEN,
                                                kind="PULSE_REVIEW",
                                                research_result=None,
                                            )
                                            record("T10_EXACT_USER")
                                            return LocalUISendResult(
                                                code, staged=possible_send, chat_url=p_chat_url,
                                                turn_ref=final_ref, assistant_decision=obs,
                                            )
                                        if kind2 == "TERMINAL":
                                            return LocalUISendResult(detail2, staged=possible_send,
                                                                     chat_url=p_chat_url, turn_ref=final_ref)
                                        if not wait:
                                            return LocalUISendResult(f"{prefix}_UNSTABLE", staged=possible_send,
                                                                     chat_url=p_chat_url, turn_ref=final_ref)
                                        last_pending = (f"{prefix}_UNSTABLE", p_chat_url, final_ref)
                                else:
                                    last_pending = (detail, p_chat_url, final_ref)
                            if not wait or time.monotonic() >= deadline:
                                break
                            remaining = deadline - time.monotonic()
                            if remaining > 0:
                                time.sleep(min(_PROJECT_POLL_SECONDS, remaining))
                        if last_pending is not None:
                            return LocalUISendResult(last_pending[0], staged=possible_send,
                                                     chat_url=last_pending[1], turn_ref=last_pending[2])
                        failure = ("PROJECT_ALIAS_RECONCILE_REQUIRED" if unverified_alias
                                   else "PROJECT_USER_TURN_UNVERIFIED")
                        return LocalUISendResult(failure, staged=possible_send)
                    while sent_page is None or time.monotonic() < deadline:
                        result, unverified_alias = correlate(sent_page)
                        if click_deadline is not None:
                            if result is not None:
                                if observed is not None and observed != result:
                                    raise ValueError("PROJECT_SERVER_ASSOCIATION_AMBIGUOUS")
                                observed = result
                                if result == previous and time.monotonic() < deadline:
                                    return observed_turn(code, result)
                            previous = result
                            remaining = deadline - time.monotonic()
                            if remaining > 0:
                                time.sleep(min(_PROJECT_POLL_SECONDS, remaining))
                            continue
                        if result is not None:
                            if observed is not None and observed != result:
                                return LocalUISendResult("PROJECT_SERVER_ASSOCIATION_AMBIGUOUS", staged=possible_send)
                            observed = result
                            if wait:
                                time.sleep(0.1)
                            if sent_page is not None and time.monotonic() >= deadline:
                                break
                            confirmed, _ = correlate(sent_page)
                            if confirmed == result:
                                if sent_page is not None and time.monotonic() >= deadline:
                                    break
                                return observed_turn(code, result)
                            if confirmed is not None:
                                return LocalUISendResult("PROJECT_SERVER_ASSOCIATION_AMBIGUOUS", staged=possible_send)
                        if time.monotonic() >= deadline:
                            break
                        time.sleep(0.1)
                    failure = ("PROJECT_ALIAS_RECONCILE_REQUIRED" if unverified_alias
                               else "PROJECT_USER_TURN_UNVERIFIED")
                    return LocalUISendResult(failure, staged=possible_send)

                if observe:
                    return observe_turn(LOCAL_UI_EXISTING_TURN_RECONCILED, wait=False)

                # A fresh reservation gets its own direct load. Existing Project
                # tabs can carry SPA remnants or drafts and remain untouched.
                recovered = False
                nav_failure = None
                navigation_deadline = None
                if before_open is not None:
                    if direct_fresh_capture:
                        if _attached_browser is None:
                            check_connected()
                        if browser.contexts != [context]:
                            return LocalUISendResult("TARGET_PAGE_CHANGED")
                        before_open()
                        record("T03_OPENING_RESERVED")
                        revalidate()
                        if browser.contexts != [context]:
                            return LocalUISendResult("TARGET_PAGE_CHANGED")
                        record("T03_PRE_OPEN_GUARD_OK")
                        if _fresh_tab is not None:
                            previous = tuple(context.pages)
                            session = browser.new_browser_cdp_session()
                            try:
                                targets = self._project_targets(session)
                                contexts = {info.get("browserContextId") for info in targets.values()
                                            if info.get("type") == "page"}
                                if not previous or len(contexts) != 1 or browser.contexts != [context]:
                                    return LocalUISendResult("EXACT_CHAT_CONTEXT_AMBIGUOUS")
                                ctx_id, = contexts
                                tgt_id = self._background_blank(session, ctx_id, targets)
                                fresh_target = (ctx_id, tgt_id)
                                _fresh_tab(_FreshProjectTab(*fresh_target))
                                record("T03_FRESH_TAB")
                            finally:
                                with suppress(Exception):
                                    session.detach()
                            navigation_deadline = time.monotonic() + _PROJECT_NAVIGATION_MS / 1000
                            page = self._project_target_page(context, previous, fresh_target, navigation_deadline)
                        else:
                            page = context.new_page()
                            record("T03_FRESH_TAB")
                        revalidate()
                        if (page.url != "about:blank"
                                or not any(candidate is page for candidate in context.pages)
                                or browser.contexts != [context]):
                            return LocalUISendResult("TARGET_PAGE_CHANGED")
                        ctx_id, tgt_id, tgt_url = self._cdp_target_info(context, page)
                        if tgt_url != "about:blank" or (
                                fresh_target is not None and fresh_target != (ctx_id, tgt_id)):
                            return LocalUISendResult("TARGET_PAGE_CHANGED")
                        fresh_target = (ctx_id, tgt_id)
                    else:
                        check_connected()
                        existing = [(page, page.url) for page in context.pages]
                        if browser.contexts != [context]:
                            return LocalUISendResult("TARGET_PAGE_CHANGED")
                        before_open()
                        revalidate()
                        if browser.contexts != [context] or existing != [(page, page.url) for page in context.pages]:
                            return LocalUISendResult("TARGET_PAGE_CHANGED")
                        page = context.new_page()
                        record("T03_FRESH_TAB")
                        if page.url != "about:blank" or browser.contexts != [context]:
                            return LocalUISendResult("TARGET_PAGE_CHANGED")
                        revalidate()
                        if page.url != "about:blank" or page not in context.pages or browser.contexts != [context]:
                            return LocalUISendResult("TARGET_PAGE_CHANGED")
                        if can_recover:
                            ctx_id, tgt_id, tgt_url = self._cdp_target_info(context, page)
                            if tgt_url != "about:blank":
                                return LocalUISendResult("TARGET_PAGE_CHANGED")
                            fresh_target = (ctx_id, tgt_id)
                    navigation_ms = _PROJECT_NAVIGATION_MS
                    if navigation_deadline is not None:
                        navigation_ms = int((navigation_deadline - time.monotonic()) * 1000)
                        if navigation_ms <= 0:
                            return LocalUISendResult("PROJECT_CDP_UNAVAILABLE")
                    record("T04_NAVIGATION_BEGIN")
                    if selection.direct_project:
                        try:
                            page.goto(start_url, wait_until="domcontentloaded", timeout=navigation_ms)
                            record("T04_NAVIGATION_RETURNED")
                        except Exception as exc:
                            if not can_recover:
                                raise
                            nav_failure = self._classify_navigation_failure(exc, browser)
                            if nav_failure is None:
                                raise
                    else:
                        page.goto(start_url, wait_until="load", timeout=10000)
                        record("T04_NAVIGATION_RETURNED")
                    fresh_page = page

                def same_fresh_target(expected_url: str, *, require_cdp_url: bool = True) -> bool:
                    url_ok = (fresh_page.url == expected_url if expected_url == "about:blank"
                              else is_project_home_url(fresh_page.url))
                    if (browser.contexts != [context]
                            or not any(candidate is fresh_page for candidate in context.pages)
                            or not url_ok):
                        return False
                    ctx_id, tgt_id, tgt_url = self._cdp_target_info(context, fresh_page)
                    if (ctx_id, tgt_id) != fresh_target:
                        return False
                    if not require_cdp_url:
                        return True
                    return (tgt_url == expected_url if expected_url == "about:blank"
                            else is_project_home_url(tgt_url))

                def recovery_hold(code: str) -> LocalUISendResult:
                    return LocalUISendResult(code if code in {
                        "ACCOUNT_UNPROVEN", "DRAFT_PRESENT", "GENERATION_ACTIVE",
                        "PROJECT_AUTH_SURFACE", "TARGET_PAGE_CHANGED",
                    } else "PROJECT_SURFACE_UNVERIFIED")

                def attempt_recovery(mode: str, prior_clock: float) -> LocalUISendResult | None:
                    nonlocal recovered
                    if not can_recover or recovered:
                        return LocalUISendResult("PROJECT_SURFACE_UNVERIFIED")
                    expected_url = "about:blank" if mode == "blank" else start_url
                    revalidate()
                    if not same_fresh_target(expected_url):
                        return LocalUISendResult("TARGET_PAGE_CHANGED")
                    probe_args = {**args, "url": expected_url, "documentClock": prior_clock, "recoveryMode": mode}
                    probe = fresh_page.evaluate(_PROJECT_RECOVERY_PROBE, probe_args)
                    expected_ok = "RECOVERABLE_BLANK" if mode == "blank" else "RECOVERABLE_LOADING"
                    if probe != expected_ok:
                        return recovery_hold(probe) if type(probe) is str else LocalUISendResult(
                            "PROJECT_SURFACE_UNVERIFIED")
                    revalidate()
                    if not same_fresh_target(expected_url) or fresh_page.evaluate(_DOCUMENT_CLOCK) != prior_clock:
                        return LocalUISendResult("TARGET_PAGE_CHANGED")
                    recovered = True
                    try:
                        if mode == "blank":
                            fresh_page.goto(start_url, wait_until="domcontentloaded", timeout=_PROJECT_NAVIGATION_MS)
                        else:
                            fresh_page.reload(wait_until="domcontentloaded", timeout=_PROJECT_NAVIGATION_MS)
                        record("T04_NAVIGATION_RETURNED")
                    except Exception as exc:
                        if self._classify_navigation_failure(exc, browser) is not None:
                            return LocalUISendResult("PROJECT_SURFACE_UNVERIFIED")
                        raise
                    return None

                stale_clock = None
                stale_identity = None
                already_checked_ready = None
                if nav_failure is not None:
                    revalidate()
                    if browser.contexts != [context] or not any(candidate is fresh_page for candidate in context.pages):
                        return LocalUISendResult("TARGET_PAGE_CHANGED")
                    current_url = fresh_page.url
                    ctx_id, tgt_id, tgt_url = self._cdp_target_info(context, fresh_page)
                    url_matches_cdp = (tgt_url == current_url or (
                        is_project_home_url(current_url) and is_project_home_url(tgt_url)))
                    if (ctx_id, tgt_id) != fresh_target or not url_matches_cdp:
                        return LocalUISendResult("TARGET_PAGE_CHANGED")
                    if current_url == "about:blank":
                        blank_clock = fresh_page.evaluate(_DOCUMENT_CLOCK)
                        if type(blank_clock) not in (float, int) or not 0 < blank_clock < 2**53:
                            return LocalUISendResult("TARGET_PAGE_CHANGED")
                        stale_clock = blank_clock
                        hold = attempt_recovery("blank", blank_clock)
                        if hold is not None:
                            return hold
                    elif is_project_home_url(current_url):
                        matching = new_chat_candidates(fresh_page)
                        if len(matching) != 1:
                            return LocalUISendResult("PROJECT_SURFACE_AMBIGUOUS" if matching
                                                     else "PROJECT_SURFACE_UNVERIFIED")
                        page, identity, clock = matching[0]
                        expected_id = hashlib.sha256(
                            f"{fresh_target[0]}:{fresh_target[1]}:{float(clock).hex()}".encode("ascii")
                        ).hexdigest()
                        if identity != expected_id:
                            return LocalUISendResult("TARGET_PAGE_CHANGED")
                        args["documentClock"] = clock
                        ready = page.evaluate(_CHECK, args)
                        if ready == "READY":
                            already_checked_ready = (page, identity, clock, ready)
                        elif ready != "SURFACE_UNPROVEN":
                            return recovery_hold(ready)
                        else:
                            stale_clock, stale_identity = clock, identity
                            args.pop("documentClock", None)
                            hold = attempt_recovery("project", clock)
                            if hold is not None:
                                return hold
                    else:
                        return LocalUISendResult("PROJECT_SURFACE_UNVERIFIED")

                def acquire_surface(*, require_fresh: bool = False):
                    target_page = fresh_page if fresh_page is not None else pinned_page
                    if fresh_page is not None:
                        if (require_fresh and (browser.contexts != [context]
                                               or not any(candidate is fresh_page for candidate in context.pages))):
                            return None, LocalUISendResult("TARGET_PAGE_CHANGED")
                        if (not is_project_home_url(fresh_page.url)
                                or not any(candidate is fresh_page for candidate in context.pages)):
                            return None, LocalUISendResult("PROJECT_SURFACE_UNVERIFIED")
                        if require_fresh and not same_fresh_target(start_url, require_cdp_url=not direct_fresh_capture):
                            return None, LocalUISendResult("TARGET_PAGE_CHANGED")
                    elif pinned_page is not None:
                        if (browser.contexts != [context]
                                or not any(candidate is pinned_page for candidate in context.pages)
                                or not is_project_home_url(pinned_page.url)):
                            return None, LocalUISendResult("TARGET_PAGE_CHANGED")
                    found = new_chat_candidates(target_page)
                    if len(found) != 1:
                        if pinned_page is not None:
                            return None, LocalUISendResult("TARGET_PAGE_CHANGED")
                        return None, LocalUISendResult(
                            "PROJECT_SURFACE_AMBIGUOUS" if found else "PROJECT_SURFACE_UNVERIFIED")
                    candidate, cand_identity, cand_clock = found[0]
                    if require_fresh:
                        expected_id = hashlib.sha256(
                            f"{fresh_target[0]}:{fresh_target[1]}:{float(cand_clock).hex()}".encode("ascii")
                        ).hexdigest()
                        if (cand_identity != expected_id
                                or (stale_clock is not None and cand_clock == stale_clock)
                                or (stale_identity is not None and cand_identity == stale_identity)):
                            return None, LocalUISendResult("TARGET_PAGE_CHANGED")
                    return (candidate, cand_identity, cand_clock), None

                page = identity = clock = None

                def guard(*, effect=False):
                    (revalidate if effect else check_connected)()
                    if effect and is_a10_research:
                        connected = getattr(browser, "is_connected", None)
                        if callable(connected) and connected() is not True:
                            raise ValueError("PROJECT_CDP_UNAVAILABLE")
                    if native_send:
                        # Once pinned, recheck only that target in this context.
                        if (not any(candidate is page for candidate in context.pages)
                                or not is_project_home_url(page.url)
                                or witness(page, start_url) != (identity, clock)):
                            raise ValueError("TARGET_PAGE_CHANGED")
                    elif new_chat_candidates(fresh_page) != [(page, identity, clock)]:
                        raise ValueError("TARGET_PAGE_CHANGED")

                while True:
                    if already_checked_ready is not None:
                        page, identity, clock, ready = already_checked_ready
                        already_checked_ready = None
                        args["documentClock"] = clock
                    else:
                        surface, hold = acquire_surface(require_fresh=recovered)
                        if hold is not None:
                            return hold
                        page, identity, clock = surface
                        args["documentClock"] = clock
                        guard()
                        ready = page.evaluate(_CHECK, args)
                        if selection.direct_project and fresh_page is not None and ready == "SURFACE_UNPROVEN":
                            deadline = time.monotonic() + _PROJECT_READY_SECONDS
                            while ready == "SURFACE_UNPROVEN" and time.monotonic() < deadline:
                                time.sleep(_PROJECT_POLL_SECONDS)
                                guard()
                                ready = page.evaluate(_CHECK, args)
                    if ready == "SURFACE_UNPROVEN" and can_recover and not recovered:
                        stale_clock, stale_identity = clock, identity
                        args.pop("documentClock", None)
                        hold = attempt_recovery("project", clock)
                        if hold is not None:
                            return hold
                        continue
                    break
                # Recover a draft only on the document already pinned before staging, and only for the exact payload.
                staged = resume_draft and document is not None and ready == "DRAFT_PRESENT" and (
                    page.evaluate(_READY, args) is True)
                if native_send and resume_draft and ready == "READY":
                    return LocalUISendResult("PROJECT_DRAFT_RECONCILE_REQUIRED")
                if ready != "READY" and not staged:
                    return LocalUISendResult(ready if ready in {"ACCOUNT_UNPROVEN", "DRAFT_PRESENT", "GENERATION_ACTIVE",
                                                               "PROJECT_AUTH_SURFACE",
                                                               "TARGET_PAGE_CHANGED"} else "PROJECT_SURFACE_UNVERIFIED")
                if page.evaluate(_PRE_STAGE_REFS, args) != []:
                    return LocalUISendResult("PROJECT_FRESH_SURFACE_UNVERIFIED")
                guard()
                record("T05_COMPOSER_READY")
                if capture is not None:
                    capture(LocalUISurface(identity, clock, ()))
                    if _fresh_tab is not None and native_send and reserved_new_chat and fresh_page is page:
                        _fresh_tab(_FreshProjectTab(*fresh_target, identity, page))
                    return LocalUISendResult("READY")
                if _owned_click is not None:
                    tab, _ = _owned_click
                    if (_attached_browser is not browser or not reserved_new_chat
                            or tab.page is not page or tab.document != identity):
                        return LocalUISendResult("TARGET_PAGE_CHANGED")
                if not staged:
                    if before_stage is not None:
                        before_stage()
                    if before_stage is not None or revalidate_connected is not None:
                        guard(effect=True)
                    if page.evaluate(_INSERT, args) is not True:
                        return LocalUISendResult("INSERT_BLOCKED")
                    record("T06_INSERTED")
                ready_ms = _PROJECT_SEND_READY_MS if selection.direct_project else 3000
                if native_send:
                    ready_ms += _PROJECT_NATIVE_READY_GRACE_MS
                try:
                    page.wait_for_function(_READY, arg=args, timeout=ready_ms, polling=100)
                except Exception as exc:
                    if not (native_send and selection.direct_project):
                        raise
                    if not isinstance(exc, TimeoutError):
                        try:
                            from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
                        except ImportError:
                            raise exc
                        if not isinstance(exc, PlaywrightTimeoutError):
                            raise
                    try:
                        if (not any(candidate is page for candidate in context.pages)
                                or browser.contexts != [context]
                                or not is_project_home_url(page.url)):
                            return LocalUISendResult("TARGET_PAGE_CHANGED")
                        status = page.evaluate(_PROJECT_NATIVE_READY_STATUS, args)
                    except Exception:
                        return LocalUISendResult("PROJECT_CDP_UNAVAILABLE")
                    return LocalUISendResult(status if type(status) is str and status in
                                             _PROJECT_SEND_READINESS_FAILURES else "PROJECT_SEND_READY_TIMEOUT")
                record("T07_SEND_ENABLED")
                guard()
                if native_send:
                    button = page.evaluate_handle(_PROJECT_NATIVE_BUTTON, args).as_element()
                    if button is None:
                        return LocalUISendResult("SEND_BLOCKED")
                before_send()
                guard(effect=True)
                if native_send:
                    if button.evaluate(_PROJECT_NATIVE_BUTTON_CURRENT, args) is not True:
                        return LocalUISendResult("SEND_BLOCKED")
                    record("T08_CLICK_CALL")
                    possible_send = True
                    click_error = None
                    click_step = None
                    click_deadline = None
                    if _owned_click is not None:
                        if assistant_return is None:
                            click_deadline = time.monotonic() + _PROJECT_USER_OBSERVE_SECONDS
                        _owned_click[1](click_deadline)
                    try:
                        button.click(timeout=_PROJECT_NATIVE_CLICK_MS)
                    except Exception as exc:
                        click_error, click_step = self._native_click_failure(exc, browser)
                    if click_error is None:
                        record("T08_CLICK_RETURNED")
                    else:
                        record(click_step)
                        if click_step == "T08_CLICK_DISCONNECTED":
                            return LocalUISendResult("PROJECT_CDP_UNAVAILABLE", staged=True)
                    result = observe_turn(LOCAL_UI_OWNER_AUTHORIZED_TURN_OBSERVED, wait=True,
                                          sent_page=page if selection.direct_project else None,
                                          click_deadline=click_deadline)
                    if click_error is not None and result.code == "PROJECT_USER_TURN_UNVERIFIED":
                        return LocalUISendResult(click_error, staged=possible_send)
                    return result
                record("T08_CLICK_CALL")
                possible_send = True
                click = page.evaluate(_CLICK, args)
                record("T08_CLICK_RETURNED")
                if click is False:
                    possible_send = False  # The page script returned before invoking Send.
                    return LocalUISendResult("SEND_BLOCKED")
                if click != []:
                    return LocalUISendResult("PROJECT_SEND_UNVERIFIED", staged=True)
                record("T08_SEND_DISPATCH_WITNESSED")
                return observe_turn(LOCAL_UI_OWNER_AUTHORIZED_TURN_OBSERVED, wait=True)
        except Exception as exc:
            code = str(exc)
            if not isinstance(exc, ValueError) or not re.fullmatch(r"[A-Z][A-Z0-9_]{0,95}", code):
                code = "PROJECT_CDP_UNAVAILABLE"
            return LocalUISendResult(code, staged=possible_send)

    def resolve_open_dot_target_url(
        self,
        *,
        binding: ResolvedBinding,
        revalidate: Callable[[], None],
        browser=None,
        expected_sha256: str | None = None,
    ) -> tuple[str | None, str]:
        """Derive the exact approved Dot URL from an already-open verified Chrome 9444 tab.

        Read-only inventory only: never navigates, focuses, evaluates scripts on,
        or closes any manual tab, and never logs or leaks any private URL.
        """
        if (type(binding) is not ResolvedBinding or binding.cdp_endpoint != "http://127.0.0.1:9444"
                or not _is_windows() or not callable(revalidate)):
            return None, "PROJECT_TARGET_UNVERIFIED"
        expected = _OWNER_DOT_URL_SHA256 if expected_sha256 is None else expected_sha256
        if type(expected) is not str or re.fullmatch(r"[0-9a-f]{64}", expected) is None:
            return None, "DOT_TARGET_INVALID"
        try:
            revalidate()
            connection = (nullcontext(browser) if browser is not None
                          else self.inventory._browser(binding.cdp_endpoint))
            with connection as attached:
                contexts = list(attached.contexts)
                if len(contexts) != 1:
                    return None, "EXACT_CHAT_CONTEXT_AMBIGUOUS"
                context = contexts[0]
                pages = list(context.pages)
                if len(pages) > 64:
                    return None, "DOT_TARGET_AMBIGUOUS"
                matches = []
                for page in pages:
                    url = getattr(page, "url", None)
                    if (type(url) is str and url.isascii() and _DOT_URL.fullmatch(url) is not None
                            and hashlib.sha256(url.encode("utf-8")).hexdigest() == expected):
                        ctx_id, tgt_id, cdp_url = self._cdp_target_info(context, page)
                        if cdp_url != url:
                            return None, "DOT_TARGET_UNVERIFIED"
                        matches.append((page, url, (ctx_id, tgt_id)))
                if not matches:
                    return None, "DOT_TARGET_NOT_FOUND"
                if len(matches) != 1:
                    return None, "DOT_TARGET_AMBIGUOUS"
                matched_page, matched_url, matched_target = matches[0]
                revalidate()
                if (list(attached.contexts) != contexts
                        or not any(candidate is matched_page for candidate in context.pages)
                        or matched_page.url != matched_url):
                    return None, "TARGET_PAGE_CHANGED"
                ctx_id, tgt_id, cdp_url = self._cdp_target_info(context, matched_page)
                if (ctx_id, tgt_id) != matched_target or cdp_url != matched_url:
                    return None, "TARGET_PAGE_CHANGED"
                return matched_url, "READY"
        except Exception as exc:
            code = str(exc)
            if isinstance(exc, ValueError) and re.fullmatch(r"[A-Z][A-Z0-9_]{0,95}", code):
                return None, code
            return None, "PROJECT_CDP_UNAVAILABLE"

    def observe_open_dot_owner_account(
        self,
        *,
        binding: ResolvedBinding,
        owner_user_ref: str,
        revalidate: Callable[[], None],
        browser=None,
    ) -> tuple[str | None, str]:
        """Read an account marker only with a previously authenticated owner USER witness.

        The calling native owner must establish the historical ref independently
        and revalidate protected owner/Chrome custody. This observation alone
        never enrolls an account or grants Send. No tab is opened, selected,
        closed or navigated. Raw account is private to that caller.
        """
        return self._observe_open_dot_owner(
            binding=binding, owner_user_ref=owner_user_ref, revalidate=revalidate,
            browser=browser, expected_owner_text=None,
        )

    def observe_open_dot_owner_room(
        self, *, binding: ResolvedBinding, owner_user_ref: str, expected_owner_text: str,
        revalidate: Callable[[], None], browser=None,
    ) -> tuple[bool, str]:
        """Observe the exact privately authenticated USER row, not a login ID.

        Intended as evidence for review of a room-bound policy, never activation.
        No raw identity is fabricated; the existing account verifier remains strict.
        """
        if type(expected_owner_text) is not str or not 0 < len(expected_owner_text) <= 8192:
            return False, "A03_BRAIN_OWNER_ROOM_UNPROVEN"
        value, code = self._observe_open_dot_owner(
            binding=binding, owner_user_ref=owner_user_ref, revalidate=revalidate,
            browser=browser, expected_owner_text=expected_owner_text,
        )
        return value is True, "OWNER_ROOM_WITNESSED" if value is True else code

    def observe_open_dot_owner_room_witness(
        self, *, binding: ResolvedBinding, owner_user_ref: str, expected_owner_text: str,
        native_run_sha256: str, source_sha: str, revalidate: Callable[[], None], browser=None,
    ) -> tuple[A03OwnerRoomWitness | None, str]:
        """Bind actual private room observation to a separately verified native Run.

        The trusted caller must derive the Run/source from protected owner
        custody and revalidate that same commitment, not from a message or
        an untrusted callback. This provides no enrollment or send authority.
        """
        if (type(expected_owner_text) is not str or not 0 < len(expected_owner_text) <= 8192
                or type(native_run_sha256) is not str
                or re.fullmatch(r"[0-9a-f]{64}", native_run_sha256) is None
                or type(source_sha) is not str or re.fullmatch(r"[0-9a-f]{40}", source_sha) is None):
            return None, "A03_BRAIN_OWNER_ROOM_UNPROVEN"
        value, code = self._observe_open_dot_owner(
            binding=binding, owner_user_ref=owner_user_ref, revalidate=revalidate, browser=browser,
            expected_owner_text=expected_owner_text, room_run=(native_run_sha256, source_sha),
        )
        return value if type(value) is A03OwnerRoomWitness else None, code

    def observe_open_dot_owner_room_commitment(
        self, *, binding: ResolvedBinding, owner_user_ref: str, owner_body_sha256: str,
        native_run_sha256: str, source_sha: str, revalidate: Callable[[], None], browser=None,
    ) -> tuple[A03OwnerRoomWitness | None, str]:
        """Read the exact original USER row using only a trusted body commitment.

        The protected native caller independently authenticates the ref and
        digest. Raw DOM text remains ephemeral in this process; it is not
        returned, recorded or authority. The witness is bound to this document.
        """
        if (type(owner_body_sha256) is not str or re.fullmatch(r"[0-9a-f]{64}", owner_body_sha256) is None
                or type(native_run_sha256) is not str or re.fullmatch(r"[0-9a-f]{64}", native_run_sha256) is None
                or type(source_sha) is not str or re.fullmatch(r"[0-9a-f]{40}", source_sha) is None):
            return None, "A03_BRAIN_OWNER_ROOM_UNPROVEN"
        value, code = self._observe_open_dot_owner(
            binding=binding, owner_user_ref=owner_user_ref, revalidate=revalidate, browser=browser,
            expected_owner_text=None, room_run=(native_run_sha256, source_sha),
            expected_owner_body_sha256=owner_body_sha256,
        )
        return value if type(value) is A03OwnerRoomWitness else None, code

    @staticmethod
    def _read_a03_room_body_commitment(page, args, guard, expected_sha256: str) -> bool:
        guard()
        first = page.evaluate(_A03_DOT_OWNER_ROOM_TEXT, args)
        guard()
        second = page.evaluate(_A03_DOT_OWNER_ROOM_TEXT, args)
        guard()
        return (type(first) is str and type(second) is str and first == second
                and 0 < len(first) <= 8192
                and hashlib.sha256(first.encode("utf-8")).hexdigest() == expected_sha256)

    def _observe_owned_dot_owner_room_commitment(
        self, *, binding: ResolvedBinding, browser, tab: _FreshProjectTab,
        anchor: A03OwnerRoomAnchor, native_run_sha256: str, source_sha: str,
        revalidate: Callable[[], None],
    ) -> tuple[A03OwnerRoomWitness | None, str]:
        """Verify the exact held page for a private room policy before effect.

        Unlike enrollment, other same-URL tabs may exist. They neither prove
        nor replace the reserved page. The caller owns the actual reservation
        and current Run check; this read neither opens a tab nor grants Send.
        """
        failure = "A03_BRAIN_OWNER_ROOM_UNPROVEN"
        if (type(binding) is not ResolvedBinding or binding.cdp_endpoint != "http://127.0.0.1:9444"
                or binding.route_id != "decision-project" or type(binding.generation) is not int
                or binding.generation <= 0 or not _is_windows()
                or not callable(revalidate) or type(anchor) is not A03OwnerRoomAnchor
                or type(tab) is not _FreshProjectTab or tab.page is None
                or type(tab.document) is not str or re.fullmatch(r"[0-9a-f]{64}", tab.document) is None
                or type(native_run_sha256) is not str or re.fullmatch(r"[0-9a-f]{64}", native_run_sha256) is None
                or type(source_sha) is not str or re.fullmatch(r"[0-9a-f]{40}", source_sha) is None):
            return None, failure
        try:
            revalidate()
            url = tab.expected_url
            target_sha = _validate_dot_target_url(url, expected_sha256=anchor.target_sha256)
            if target_sha != _OWNER_DOT_URL_SHA256:
                return None, failure
            context, = browser.contexts
            page = tab.page
            target = (tab.context_id, tab.target_id, url)
            if (sum(candidate is page for candidate in context.pages) != 1
                    or page.url != url or self._cdp_target_info(context, page) != target):
                return None, failure
            clock = page.evaluate(_DOCUMENT_CLOCK)
            if (type(clock) not in (int, float) or not 0 < clock < 2**53
                    or hashlib.sha256(f"{target[0]}:{target[1]}:{float(clock).hex()}".encode("ascii")).hexdigest()
                    != tab.document):
                return None, failure

            def guard():
                revalidate()
                contexts = list(browser.contexts)
                if (len(contexts) != 1 or contexts[0] is not context
                        or sum(candidate is page for candidate in context.pages) != 1
                        or page.url != url or self._cdp_target_info(context, page) != target
                        or page.evaluate(_DOCUMENT_CLOCK) != clock):
                    raise ValueError("TARGET_PAGE_CHANGED")

            args = {**_ARGS, "url": url, "documentClock": clock, "project": False,
                    "dotTarget": True, "nativeProjectSend": True, "ownerUserRef": anchor.owner_user_ref}
            if not self._read_a03_room_body_commitment(page, args, guard, anchor.owner_body_sha256):
                return None, failure
            evidence = A03OwnerRoomWitness(target_sha, tab.document, native_run_sha256, source_sha,
                                           anchor.owner_user_ref, anchor.owner_body_sha256)
            _ISSUED_A03_OWNER_ROOM_WITNESSES[id(evidence)] = evidence
            if not anchor.matches(evidence, native_run_sha256=native_run_sha256, source_sha=source_sha,
                                  document_sha256=tab.document):
                return None, failure
            return evidence, "OWNER_ROOM_WITNESSED"
        except Exception:
            return None, failure

    def _observe_open_dot_owner(
        self, *, binding: ResolvedBinding, owner_user_ref: str, revalidate: Callable[[], None],
        browser, expected_owner_text: str | None, room_run: tuple[str, str] | None = None,
        expected_owner_body_sha256: str | None = None,
    ) -> tuple[str | bool | A03OwnerRoomWitness | None, str]:
        room_mode = expected_owner_text is not None or expected_owner_body_sha256 is not None
        failure = "A03_BRAIN_OWNER_ROOM_UNPROVEN" if room_mode else "A03_BRAIN_OWNER_ACCOUNT_UNPROVEN"
        if (type(binding) is not ResolvedBinding or binding.cdp_endpoint != "http://127.0.0.1:9444"
                or not _is_windows() or not callable(revalidate)
                or type(owner_user_ref) is not str or re.fullmatch(r"Sentinel_[a-f0-9]{32}", owner_user_ref) is None):
            return None, failure
        try:
            revalidate()
            connection = (nullcontext(browser) if browser is not None
                          else self.inventory._browser(binding.cdp_endpoint))
            with connection as attached:
                url, code = self.resolve_open_dot_target_url(binding=binding, revalidate=revalidate, browser=attached)
                if code != "READY":
                    return None, code
                context, = attached.contexts
                matches = [p for p in context.pages if p.url == url]
                if len(matches) != 1:
                    return None, "DOT_TARGET_AMBIGUOUS"
                page, = matches
                target = self._cdp_target_info(context, page)
                clock = page.evaluate(_DOCUMENT_CLOCK)
                if type(clock) not in (int, float) or not 0 < clock < 2**53 or target[2] != url:
                    return None, "TARGET_PAGE_CHANGED"

                def guard():
                    revalidate()
                    contexts = list(attached.contexts)
                    matched = [p for p in context.pages if p.url == url]
                    if (len(contexts) != 1 or contexts[0] is not context
                            or len(matched) != 1 or matched[0] is not page
                            or self._cdp_target_info(context, page) != target
                            or page.evaluate(_DOCUMENT_CLOCK) != clock or page.url != url):
                        raise ValueError("TARGET_PAGE_CHANGED")

                args = {**_ARGS, "url": url, "documentClock": clock, "project": False,
                        "dotTarget": True, "nativeProjectSend": True, "ownerUserRef": owner_user_ref}
                probe = _A03_DOT_OWNER_ACCOUNT
                if expected_owner_body_sha256 is not None:
                    if not self._read_a03_room_body_commitment(page, args, guard, expected_owner_body_sha256):
                        return None, failure
                    body_sha256 = expected_owner_body_sha256
                else:
                    if room_mode:
                        probe = _A03_DOT_OWNER_ROOM
                        args["text"] = expected_owner_text
                    guard()
                    first = page.evaluate(probe, args)
                    guard()
                    second = page.evaluate(probe, args)
                    guard()
                    if room_mode:
                        if first is not True or second is not True:
                            return None, failure
                        body_sha256 = hashlib.sha256(expected_owner_text.encode("utf-8")).hexdigest()
                if room_mode:
                    if room_run is None:
                        return True, "OWNER_ROOM_WITNESSED"
                    # Commit the exact observed document, not the original
                    # manually-open tab as a future send document.
                    document = hashlib.sha256(
                        f"{target[0]}:{target[1]}:{float(clock).hex()}".encode("ascii")
                    ).hexdigest()
                    evidence = A03OwnerRoomWitness(
                        hashlib.sha256(url.encode("utf-8")).hexdigest(), document,
                        room_run[0], room_run[1], owner_user_ref,
                        body_sha256,
                    )
                    _ISSUED_A03_OWNER_ROOM_WITNESSES[id(evidence)] = evidence
                    return evidence, "OWNER_ROOM_WITNESSED"
                if (type(first) is not str or first != second
                        or re.fullmatch(r"[A-Za-z0-9_.:@-]{1,256}", first) is None):
                    return None, failure
                return first, "READY"
        except Exception:
            # Do not leak raw browser/DOM/account/URL values via exception text.
            return None, failure

    def resolve_dot_reconcile_url(
        self,
        *,
        binding: ResolvedBinding,
        revalidate: Callable[[], None],
        browser=None,
        expected_sha256: str | None = None,
        document: str | None = None,
    ) -> tuple[str | None, str]:
        """Resolve the exact frozen Dot URL for read-only A10 reconciliation.

        Allows coexistence of a manual Dot tab and the reservation's own still-open
        owned tab (matching ``document``). Never mutates, navigates, or closes tabs.
        """
        if (type(binding) is not ResolvedBinding or binding.cdp_endpoint != "http://127.0.0.1:9444"
                or not _is_windows() or not callable(revalidate)):
            return None, "PROJECT_TARGET_UNVERIFIED"
        expected = _OWNER_DOT_URL_SHA256 if expected_sha256 is None else expected_sha256
        if type(expected) is not str or re.fullmatch(r"[0-9a-f]{64}", expected) is None:
            return None, "DOT_TARGET_INVALID"
        if document is not None and (type(document) is not str or re.fullmatch(r"[0-9a-f]{64}", document) is None):
            return None, "PROJECT_DOORBELL_INVALID"
        try:
            revalidate()
            connection = (nullcontext(browser) if browser is not None
                          else self.inventory._browser(binding.cdp_endpoint))
            with connection as attached:
                contexts = list(attached.contexts)
                if len(contexts) != 1:
                    return None, "EXACT_CHAT_CONTEXT_AMBIGUOUS"
                context = contexts[0]
                pages = list(context.pages)
                if len(pages) > 64:
                    return None, "DOT_TARGET_AMBIGUOUS"
                matches = []
                for page in pages:
                    url = getattr(page, "url", None)
                    if (type(url) is str and url.isascii() and _DOT_URL.fullmatch(url) is not None
                            and hashlib.sha256(url.encode("utf-8")).hexdigest() == expected):
                        ctx_id, tgt_id, cdp_url = self._cdp_target_info(context, page)
                        if cdp_url != url:
                            return None, "DOT_TARGET_UNVERIFIED"
                        matches.append((page, url, (ctx_id, tgt_id)))
                if not matches:
                    return None, "DOT_TARGET_NOT_FOUND"
                urls = {m_url for _, m_url, _ in matches}
                if len(urls) != 1:
                    return None, "DOT_TARGET_AMBIGUOUS"
                matched_url = next(iter(urls))
                if len(matches) == 1:
                    matched_page, _, matched_target = matches[0]
                    revalidate()
                    if (list(attached.contexts) != contexts
                            or not any(candidate is matched_page for candidate in context.pages)
                            or matched_page.url != matched_url):
                        return None, "TARGET_PAGE_CHANGED"
                    ctx_id, tgt_id, cdp_url = self._cdp_target_info(context, matched_page)
                    if (ctx_id, tgt_id) != matched_target or cdp_url != matched_url:
                        return None, "TARGET_PAGE_CHANGED"
                    return matched_url, "READY"
                if document is None:
                    return None, "DOT_TARGET_AMBIGUOUS"
                owned = []
                for page, url, (ctx_id, tgt_id) in matches:
                    try:
                        clock = page.evaluate(_DOCUMENT_CLOCK)
                    except Exception:
                        continue
                    if type(clock) not in (int, float) or not 0 < clock < 2**53:
                        continue
                    commitment = hashlib.sha256(
                        f"{ctx_id}:{tgt_id}:{float(clock).hex()}".encode("ascii")
                    ).hexdigest()
                    if commitment == document:
                        owned.append((page, (ctx_id, tgt_id), clock))
                if len(owned) != 1:
                    return None, "DOT_TARGET_AMBIGUOUS"
                matched_page, matched_target, matched_clock = owned[0]
                revalidate()
                if (list(attached.contexts) != contexts
                        or not any(candidate is matched_page for candidate in context.pages)
                        or matched_page.url != matched_url
                        or matched_page.evaluate(_DOCUMENT_CLOCK) != matched_clock):
                    return None, "TARGET_PAGE_CHANGED"
                ctx_id, tgt_id, cdp_url = self._cdp_target_info(context, matched_page)
                if (ctx_id, tgt_id) != matched_target or cdp_url != matched_url:
                    return None, "TARGET_PAGE_CHANGED"
                return matched_url, "READY"
        except Exception as exc:
            code = str(exc)
            if isinstance(exc, ValueError) and re.fullmatch(r"[A-Z][A-Z0-9_]{0,95}", code):
                return None, code
            return None, "PROJECT_CDP_UNAVAILABLE"

    def dot_decision_ui(
        self,
        *,
        binding: ResolvedBinding,
        dot_url: str,
        message: str,
        revalidate: Callable[[], None],
        capture: Callable[[LocalUISurface], None] | None = None,
        before_open: Callable[[], None] | None = None,
        before_stage: Callable[[tuple[str, ...]], None] | None = None,
        before_send: Callable[[], None] | None = None,
        document: str | None = None,
        observe: bool = False,
        prior_refs: tuple[str, ...] = (),
        unavailable_documents: frozenset[str] = frozenset(),
        reserved_payload_sha256: str | None = None,
        note_step: Callable[[str], None] | None = None,
        revalidate_connected: Callable[[], None] | None = None,
        expected_dot_sha256: str | None = None,
        a10_research_return: tuple[str, str] | None = None,
        a03_brain_return: A03BrainDotReturn | None = None,
        a03_brain_send: A03BrainDotReturn | None = None,
        training_return: TrainingDotReturn | None = None,
        training_send: TrainingDotReturn | None = None,
        expected_user_turn_ref: str | None = None,
        on_user_turn_witnessed: Callable[[str], None] | None = None,
        account_id: str | None = None,
        a03_room_scope: A03RoomTurnScope | None = None,
        training_room_scope: TrainingRoomTurnScope | None = None,
        _fresh_tab: Callable[[_FreshProjectTab], None] | None = None,
        _observed_owned_tab: Callable[[_FreshProjectTab], None] | None = None,
        _attached_browser=None,
        _owned_click: tuple[_FreshProjectTab, Callable[[float | None], None]] | None = None,
    ) -> LocalUISendResult:
        """Deliver Wake/A10, or observe a typed outcome on the exact owner-enrolled Dot URL.

        Training return still observes a previously captured exact USER turn.
        Typed A03 and Training sends use the existing guarded capture and
        native click on one attached browser. A wire identity is not a grant.
        """
        if (type(binding) is not ResolvedBinding or binding.cdp_endpoint != "http://127.0.0.1:9444"
                or not _is_windows() or not callable(revalidate) or type(observe) is not bool):
            return LocalUISendResult("PROJECT_TARGET_UNVERIFIED")
        if not observe and not self.allow_submit:
            return LocalUISendResult("PROJECT_TARGET_UNVERIFIED")
        try:
            dot_sha256 = _validate_dot_target_url(dot_url, expected_sha256=expected_dot_sha256)
        except ValueError as exc:
            return LocalUISendResult(str(exc))
        is_training = training_return is not None
        is_training_send = training_send is not None
        is_a03_brain = a03_brain_return is not None
        is_a03_brain_send = a03_brain_send is not None
        is_typed_send = is_training_send or is_a03_brain_send
        a03_room_mode = a03_room_scope is not None
        training_room_mode = training_room_scope is not None
        if a03_room_mode and (type(a03_room_scope) is not A03RoomTurnScope or account_id is not None
                          or not (is_a03_brain or is_a03_brain_send)
                          or a03_room_scope.anchor.target_sha256 != dot_sha256):
            return LocalUISendResult("A03_BRAIN_DOT_REQUEST_INVALID")
        if training_room_mode and (
            type(training_room_scope) is not TrainingRoomTurnScope or a03_room_mode
            or account_id is not None or not (is_training or is_training_send)
            or is_a03_brain or is_a03_brain_send
            or training_room_scope.anchor.target_sha256 != dot_sha256
            or binding.route_id != "decision-project"
            or type(binding.generation) is not int or binding.generation <= 0
        ):
            return LocalUISendResult("TRAINING_DOT_REQUEST_INVALID")
        room_scope = a03_room_scope if a03_room_mode else training_room_scope
        room_mode = room_scope is not None
        if type(message) is not str or not message.isascii() or len(message) > 8192:
            return LocalUISendResult("PROJECT_DOORBELL_INVALID")
        if is_a03_brain:
            if (type(a03_brain_return) is not A03BrainDotReturn or not observe
                    or is_training or is_typed_send or a10_research_return is not None
                    or not a03_brain_return.matches_request(message)
                    or binding.route_id != "decision-project"
                    or type(binding.generation) is not int or binding.generation <= 0
                    or (account_id is None and not room_mode) or expected_dot_sha256 != _OWNER_DOT_URL_SHA256
                    or ((expected_user_turn_ref is None) != (on_user_turn_witnessed is not None))
                    or _observed_owned_tab is not None):
                return LocalUISendResult("A03_BRAIN_DOT_REQUEST_INVALID")
        elif is_a03_brain_send:
            if (type(a03_brain_send) is not A03BrainDotReturn or observe
                    or is_training or is_training_send or a10_research_return is not None
                    or not a03_brain_send.matches_request(message)
                    or binding.route_id != "decision-project"
                    or type(binding.generation) is not int or binding.generation <= 0
                    or (account_id is None and not room_mode) or expected_dot_sha256 != _OWNER_DOT_URL_SHA256
                    or expected_user_turn_ref is not None or _observed_owned_tab is not None
                    or _attached_browser is None):
                return LocalUISendResult("A03_BRAIN_DOT_REQUEST_INVALID")
        elif is_training:
            if (type(training_return) is not TrainingDotReturn or not observe or is_training_send
                    or a10_research_return is not None or not training_return.matches_request(message)
                    or (account_id is None and not training_room_mode) or expected_dot_sha256 != _OWNER_DOT_URL_SHA256
                    or expected_user_turn_ref is None or on_user_turn_witnessed is not None
                    or _observed_owned_tab is not None):
                return LocalUISendResult("TRAINING_DOT_REQUEST_INVALID")
        elif is_training_send:
            if (type(training_send) is not TrainingDotReturn or observe
                    or a10_research_return is not None or not training_send.matches_request(message)
                    or (account_id is None and not training_room_mode) or expected_dot_sha256 != _OWNER_DOT_URL_SHA256
                    or expected_user_turn_ref is not None or _observed_owned_tab is not None
                    or _attached_browser is None):
                return LocalUISendResult("TRAINING_DOT_REQUEST_INVALID")
        elif not message.startswith("[AI COMMERCE PROJECT DECISION WAKE]\n"):
            return LocalUISendResult("PROJECT_DOORBELL_INVALID")
        if (type(reserved_payload_sha256) is not str
                or reserved_payload_sha256 != hashlib.sha256(message.encode("ascii")).hexdigest()):
            return LocalUISendResult("PROJECT_PAYLOAD_CHANGED")
        if account_id is not None and (
            type(account_id) is not str or not re.fullmatch(r"[A-Za-z0-9_.:@-]{1,256}", account_id)
        ):
            return LocalUISendResult("PROJECT_DOORBELL_INVALID")
        is_a10_research = a10_research_return is not None
        if is_a10_research:
            if (type(a10_research_return) is not tuple or len(a10_research_return) != 2
                    or not all(type(v) is str and re.fullmatch(r"[0-9a-f]{64}", v) is not None
                               for v in a10_research_return)):
                return LocalUISendResult("PROJECT_DOORBELL_INVALID")
            if binding.route_id != "decision-project" or type(binding.generation) is not int or binding.generation <= 0:
                return LocalUISendResult("PROJECT_TARGET_UNVERIFIED")
        if (is_training or is_training_send) and (binding.route_id != "decision-project"
                            or type(binding.generation) is not int or binding.generation <= 0):
            return LocalUISendResult("PROJECT_TARGET_UNVERIFIED")
        if on_user_turn_witnessed is not None and not callable(on_user_turn_witnessed):
            return LocalUISendResult("PROJECT_DOORBELL_INVALID")
        valid_prior_refs = (
            type(prior_refs) is tuple and len(prior_refs) <= 8192
            and all(
                type(ref) is str
                and _UI_TURN_REF.fullmatch(ref) is not None
                and _LOCAL_UI_TURN_REF.fullmatch(ref) is None
                for ref in prior_refs
            )
            and len(set(prior_refs)) == len(prior_refs)
        )
        capture_mode = (
            not observe and capture is not None and before_open is not None
            and before_stage is None and before_send is None
            and document is None and not prior_refs and _owned_click is None
            and not is_a10_research and expected_user_turn_ref is None
            and on_user_turn_witnessed is None and _observed_owned_tab is None
        )
        send_mode = (
            not observe and capture is None and before_open is None
            and before_stage is not None and before_send is not None
            and type(document) is str and re.fullmatch(r"[0-9a-f]{64}", document) is not None
            and valid_prior_refs
            and expected_user_turn_ref is None
            and _observed_owned_tab is None
            and (on_user_turn_witnessed is None or is_a10_research or is_typed_send)
            and _attached_browser is not None and _owned_click is not None
        )
        observe_mode = (
            observe and capture is None and before_open is None
            and before_stage is None and before_send is None
            and _owned_click is None and _fresh_tab is None
            and (is_a10_research or is_training or is_a03_brain)
            and type(document) is str and re.fullmatch(r"[0-9a-f]{64}", document) is not None
            and valid_prior_refs
            and (expected_user_turn_ref is None or (
                type(expected_user_turn_ref) is str
                and _UI_TURN_REF.fullmatch(expected_user_turn_ref) is not None
                and _LOCAL_UI_TURN_REF.fullmatch(expected_user_turn_ref) is None
                and expected_user_turn_ref not in prior_refs
            ))
        )
        if is_typed_send and not (
            (capture_mode and callable(capture) and callable(before_open) and callable(_fresh_tab))
            or (send_mode and callable(before_stage) and callable(before_send)
                and callable(on_user_turn_witnessed))
        ):
            return LocalUISendResult("A03_BRAIN_DOT_REQUEST_INVALID" if is_a03_brain_send
                                     else "TRAINING_DOT_REQUEST_INVALID")
        if sum((capture_mode, send_mode, observe_mode)) != 1:
            return LocalUISendResult("PROJECT_DOORBELL_INVALID")

        response_prefix = "TRAINING_DOT" if is_training else ("A03_BRAIN_DOT" if is_a03_brain else "A10_RESEARCH")
        if is_a03_brain:
            reply_binding = (a03_brain_return.request_sha256, a03_brain_return.reservation_id)
        else:
            reply_binding = ((training_return.request_sha256, training_return.reservation_id)
                             if is_training else a10_research_return)

        args = {
            **_ARGS,
            "url": dot_url,
            "text": message,
            "project": False,
            "dotTarget": True,
            "nativeProjectSend": True,
            "priorRefs": list(prior_refs),
        }
        if account_id is not None:
            args["account_id"] = account_id
        if room_mode:
            args["a03OwnerRoomMode"] = True
        possible_send = False
        check_connected = revalidate_connected or revalidate

        def record(step: str) -> None:
            if note_step is not None:
                note_step(step)

        try:
            if _attached_browser is None:
                revalidate()
                record("T02_CDP_CONNECT_BEGIN")
            else:
                check_connected()
            connection = (nullcontext(_attached_browser) if _attached_browser is not None
                          else self.inventory._browser(binding.cdp_endpoint))
            with connection as browser:
                if _attached_browser is None:
                    record("T02_CDP_CONNECTED")
                if len(browser.contexts) != 1:
                    return LocalUISendResult("EXACT_CHAT_CONTEXT_AMBIGUOUS")
                context = browser.contexts[0]
                fresh_page = None
                fresh_target = None
                pinned_page = (
                    _owned_click[0].page
                    if (_owned_click is not None and _attached_browser is browser and send_mode)
                    else None
                )
                pinned_target = (
                    (_owned_click[0].context_id, _owned_click[0].target_id)
                    if pinned_page is not None else None
                )
                if send_mode and (pinned_page is None or _owned_click[0].document != document
                                  or _owned_click[0].expected_url != dot_url):
                    return LocalUISendResult("TARGET_PAGE_CHANGED")

                def dot_witness(page, *, post_send: bool = False, expected_target=None):
                    if browser.contexts != [context]:
                        raise ValueError("PROJECT_POST_SEND_CONTEXT_CHANGED" if post_send else "TARGET_PAGE_CHANGED")
                    if not any(candidate is page for candidate in context.pages):
                        raise ValueError("PROJECT_POST_SEND_PAGE_MISSING" if post_send else "TARGET_PAGE_CHANGED")
                    try:
                        clock = page.evaluate(_DOCUMENT_CLOCK)
                    except Exception as exc:
                        if post_send:
                            if browser.contexts != [context]:
                                raise ValueError("PROJECT_POST_SEND_CONTEXT_CHANGED") from exc
                            if not any(candidate is page for candidate in context.pages):
                                raise ValueError("PROJECT_POST_SEND_PAGE_MISSING") from exc
                            raise ValueError("PROJECT_CDP_UNAVAILABLE") from exc
                        raise
                    if type(clock) not in (float, int) or not 0 < clock < 2**53:
                        raise ValueError("PROJECT_POST_SEND_CLOCK_UNPROVEN" if post_send else "TARGET_PAGE_CHANGED")
                    try:
                        ctx_id, tgt_id, tgt_url = self._cdp_target_info(context, page, post_send=post_send)
                    except ValueError:
                        if post_send:
                            if browser.contexts != [context]:
                                raise ValueError("PROJECT_POST_SEND_CONTEXT_CHANGED") from None
                            if not any(candidate is page for candidate in context.pages):
                                raise ValueError("PROJECT_POST_SEND_PAGE_MISSING") from None
                        raise
                    target_pin = expected_target if expected_target is not None else (
                        fresh_target if fresh_page is page else
                        pinned_target if pinned_page is page else None
                    )
                    if target_pin is None or (ctx_id, tgt_id) != target_pin:
                        raise ValueError("PROJECT_POST_SEND_DOCUMENT_CHANGED" if post_send else "TARGET_PAGE_CHANGED")
                    current_url = page.url
                    if (type(tgt_url) is not str or type(current_url) is not str
                            or tgt_url != dot_url or current_url != dot_url
                            or hashlib.sha256(tgt_url.encode("utf-8")).hexdigest() != dot_sha256
                            or hashlib.sha256(current_url.encode("utf-8")).hexdigest() != dot_sha256):
                        raise ValueError("PROJECT_POST_SEND_ROUTE_UNPROVEN" if post_send else "TARGET_PAGE_CHANGED")
                    if browser.contexts != [context]:
                        raise ValueError("PROJECT_POST_SEND_CONTEXT_CHANGED" if post_send else "TARGET_PAGE_CHANGED")
                    if not any(candidate is page for candidate in context.pages):
                        raise ValueError("PROJECT_POST_SEND_PAGE_MISSING" if post_send else "TARGET_PAGE_CHANGED")
                    commitment = hashlib.sha256(
                        f"{ctx_id}:{tgt_id}:{float(clock).hex()}".encode("ascii")
                    ).hexdigest()
                    return commitment, clock

                def prove_room(page, target, doc):
                    if not room_mode:
                        return
                    witness, code = self._observe_owned_dot_owner_room_commitment(
                        binding=binding, browser=browser,
                        tab=_FreshProjectTab(*target, doc, page, dot_url),
                        anchor=room_scope.anchor, native_run_sha256=room_scope.native_run_sha256,
                        source_sha=room_scope.source_sha, revalidate=revalidate,
                    )
                    if (code != "OWNER_ROOM_WITNESSED" or not room_scope.anchor.matches(
                        witness, native_run_sha256=room_scope.native_run_sha256,
                        source_sha=room_scope.source_sha, document_sha256=doc,
                    )):
                        raise ValueError("TRAINING_OWNER_ROOM_UNPROVEN" if training_room_mode
                                         else "A03_BRAIN_OWNER_ROOM_UNPROVEN")

                def valid_dot_ref(ref: object) -> bool:
                    return (
                        type(ref) is str
                        and _UI_TURN_REF.fullmatch(ref) is not None
                        and _LOCAL_UI_TURN_REF.fullmatch(ref) is None
                        and ref not in prior_refs
                    )

                def sample_dot_final_json(
                    obs_page,
                    *,
                    obs_target: tuple[str, str],
                    obs_doc: str,
                    obs_clock: float,
                    user_ref_pin: str | None,
                    post_send: bool,
                ):
                    expected_req_sha, expected_res_id = reply_binding
                    revalidate()
                    wit_doc, wit_clock = dot_witness(obs_page, post_send=post_send, expected_target=obs_target)
                    if (wit_doc, wit_clock) != (obs_doc, obs_clock):
                        raise ValueError("PROJECT_POST_SEND_DOCUMENT_CHANGED")
                    prove_room(obs_page, obs_target, obs_doc)
                    read_args = {
                        **args,
                        "documentClock": obs_clock,
                        "expectedRequestSha256": expected_req_sha,
                        "expectedReservationId": expected_res_id,
                        "assistantMaxChars": (training_return.response_max_bytes
                                              if is_training else (_A03_BRAIN_DOT_MAX_BYTES if is_a03_brain
                                                                   else _A10_RESEARCH_RESPONSE_MAX_CHARS)),
                    }
                    if user_ref_pin is not None:
                        read_args["expectedUserRef"] = user_ref_pin
                    if is_training:
                        read_args["trainingReturn"] = True
                    if is_a03_brain:
                        read_args["a03BrainReturn"] = True
                    raw = obs_page.evaluate(_DOT_ASSISTANT_RESEARCH, read_args)
                    prove_room(obs_page, obs_target, obs_doc)
                    parsed_sample = _parse_dot_final_sample(
                        raw, prior_refs=prior_refs, user_ref_pin=user_ref_pin,
                        response_prefix=response_prefix, reply_binding=reply_binding,
                        training_return=training_return if is_training else None,
                        a03_brain_return=a03_brain_return if is_a03_brain else None,
                    )
                    if parsed_sample[0] == "COMPLETE":
                        revalidate()
                        if dot_witness(obs_page, post_send=post_send, expected_target=obs_target) != (obs_doc, obs_clock):
                            raise ValueError("PROJECT_POST_SEND_DOCUMENT_CHANGED")
                    return parsed_sample

                def read_stable_dot_final_json(
                    obs_page,
                    *,
                    obs_target: tuple[str, str],
                    obs_doc: str,
                    obs_clock: float,
                    user_ref_pin: str | None,
                    recovered_by_turn_ref: bool,
                    success_code: str,
                    post_send: bool,
                ) -> LocalUISendResult:
                    expected_req_sha, expected_res_id = reply_binding
                    kind1, detail1, seen_ref1 = sample_dot_final_json(
                        obs_page,
                        obs_target=obs_target,
                        obs_doc=obs_doc,
                        obs_clock=obs_clock,
                        user_ref_pin=user_ref_pin,
                        post_send=post_send,
                    )
                    persisted_user_ref = user_ref_pin
                    if persisted_user_ref is None and seen_ref1 is not None and kind1 != "COMPLETE":
                        # Confirm newly discovered USER turn stably before persisting witness.
                        _, _, seen_ref_u2 = sample_dot_final_json(
                            obs_page,
                            obs_target=obs_target,
                            obs_doc=obs_doc,
                            obs_clock=obs_clock,
                            user_ref_pin=seen_ref1,
                            post_send=post_send,
                        )
                        if seen_ref_u2 == seen_ref1:
                            persisted_user_ref = seen_ref1
                            if on_user_turn_witnessed is not None:
                                on_user_turn_witnessed(persisted_user_ref)
                    if kind1 != "COMPLETE":
                        return LocalUISendResult(
                            detail1,
                            staged=possible_send,
                            turn_ref=persisted_user_ref,
                            chat_url=None,
                            dot_target_sha256=dot_sha256 if persisted_user_ref is not None else None,
                            document=document if persisted_user_ref is not None else None,
                        )
                    u_ref1, a_ref1, direct1, reply_to1, author1, parsed1, raw_bytes1, raw_sha1 = detail1
                    kind2, detail2, seen_ref2 = sample_dot_final_json(
                        obs_page,
                        obs_target=obs_target,
                        obs_doc=obs_doc,
                        obs_clock=obs_clock,
                        user_ref_pin=u_ref1,
                        post_send=post_send,
                    )
                    if kind2 == "TERMINAL":
                        if persisted_user_ref is None and seen_ref2 == u_ref1 and on_user_turn_witnessed is not None:
                            persisted_user_ref = u_ref1
                            on_user_turn_witnessed(persisted_user_ref)
                        return LocalUISendResult(
                            detail2,
                            staged=possible_send,
                            turn_ref=persisted_user_ref,
                            chat_url=None,
                            dot_target_sha256=dot_sha256 if persisted_user_ref is not None else None,
                            document=document if persisted_user_ref is not None else None,
                        )
                    if kind2 != "COMPLETE" or detail2 != detail1:
                        if persisted_user_ref is None and seen_ref2 == u_ref1 and on_user_turn_witnessed is not None:
                            persisted_user_ref = u_ref1
                            on_user_turn_witnessed(persisted_user_ref)
                        # Two conflicting completed reads are not a pending render.
                        code = ("TRAINING_DOT_RESPONSE_CONFLICT" if is_training and kind2 == "COMPLETE"
                                else f"{response_prefix}_RESPONSE_UNSTABLE")
                        return LocalUISendResult(
                            code,
                            staged=possible_send,
                            turn_ref=persisted_user_ref,
                            chat_url=None,
                            dot_target_sha256=dot_sha256 if persisted_user_ref is not None else None,
                            document=document if persisted_user_ref is not None else None,
                        )
                    if persisted_user_ref is None:
                        persisted_user_ref = u_ref1
                        if on_user_turn_witnessed is not None:
                            on_user_turn_witnessed(persisted_user_ref)
                    if is_training:
                        record("T10_EXACT_USER")
                        witness = DotTrainingOutcomeWitness(
                            training_return, parsed1, raw_bytes1, raw_sha1, reserved_payload_sha256,
                            dot_sha256, account_id, document, u_ref1, a_ref1, direct1, reply_to1,
                            training_room_scope,
                        )
                        _ISSUED_TRAINING_DOT_WITNESSES[id(witness)] = witness
                        return LocalUISendResult(
                            success_code, turn_ref=u_ref1, dot_target_sha256=dot_sha256, document=document,
                            assistant_training=witness,
                        )
                    record("T10_EXACT_USER")
                    return _issue_dot_final_observation(
                        detail1, detail2, reply_binding=reply_binding,
                        reserved_payload_sha256=reserved_payload_sha256,
                        dot_sha256=dot_sha256, account_id=account_id, document=document,
                        obs_doc=obs_doc, recovered_by_turn_ref=recovered_by_turn_ref,
                        success_code=success_code, possible_send=possible_send,
                        a03_brain_return=a03_brain_return if is_a03_brain else None,
                        room_anchor_sha256=a03_room_scope.anchor.commitment if a03_room_mode else None,
                    )

                if observe_mode:
                    pages = list(context.pages)
                    if len(pages) > 64:
                        return LocalUISendResult("DOT_TARGET_AMBIGUOUS")
                    dot_tabs = []
                    unreadable_clock = False
                    for candidate in pages:
                        c_url = getattr(candidate, "url", None)
                        if (type(c_url) is not str or c_url != dot_url
                                or hashlib.sha256(c_url.encode("utf-8")).hexdigest() != dot_sha256):
                            continue
                        ctx_id, tgt_id, cdp_url = self._cdp_target_info(context, candidate, post_send=True)
                        if (type(cdp_url) is not str or cdp_url != dot_url
                                or hashlib.sha256(cdp_url.encode("utf-8")).hexdigest() != dot_sha256):
                            return LocalUISendResult("DOT_TARGET_UNVERIFIED")
                        try:
                            c_clock = candidate.evaluate(_DOCUMENT_CLOCK)
                        except Exception:
                            unreadable_clock = True
                            continue
                        if type(c_clock) not in (int, float) or not 0 < c_clock < 2**53:
                            continue
                        c_doc = hashlib.sha256(
                            f"{ctx_id}:{tgt_id}:{float(c_clock).hex()}".encode("ascii")
                        ).hexdigest()
                        dot_tabs.append((candidate, (ctx_id, tgt_id), c_doc, c_clock))
                    owned_matches = [entry for entry in dot_tabs if entry[2] == document]
                    if len(owned_matches) > 1:
                        return LocalUISendResult("PROJECT_SERVER_ASSOCIATION_AMBIGUOUS")
                    if len(owned_matches) == 1:
                        obs_page, obs_target, obs_doc, obs_clock = owned_matches[0]
                        recovered_by_turn_ref = False
                        if _observed_owned_tab is not None:
                            _observed_owned_tab(_FreshProjectTab(obs_target[0], obs_target[1], obs_doc, obs_page, dot_url))
                    else:
                        # Owned tab disappeared/restarted: inspect the exact frozen Dot route
                        # read-only ONLY if old stable verified USER turn ref was persisted.
                        if (is_training or room_mode) and unreadable_clock:
                            # Cannot tell whether the original document is among the
                            # unreadable tabs. A later read must still prove its exact hash.
                            return LocalUISendResult("PROJECT_CDP_UNAVAILABLE")
                        if is_training or room_mode or expected_user_turn_ref is None:
                            return LocalUISendResult("PROJECT_POST_SEND_PAGE_MISSING")
                        if not dot_tabs:
                            return LocalUISendResult("PROJECT_POST_SEND_PAGE_MISSING")
                        if len(dot_tabs) != 1:
                            return LocalUISendResult("DOT_TARGET_AMBIGUOUS")
                        obs_page, obs_target, obs_doc, obs_clock = dot_tabs[0]
                        recovered_by_turn_ref = True
                    return read_stable_dot_final_json(
                        obs_page,
                        obs_target=obs_target,
                        obs_doc=obs_doc,
                        obs_clock=obs_clock,
                        user_ref_pin=expected_user_turn_ref,
                        recovered_by_turn_ref=recovered_by_turn_ref,
                        success_code=LOCAL_UI_EXISTING_TURN_RECONCILED,
                        post_send=True,
                    )

                def valid_dot_refs(refs: object) -> bool:
                    return (type(refs) is list and len(refs) <= 8192
                            and all(type(ref) is str and _UI_TURN_REF.fullmatch(ref) is not None
                                    and _LOCAL_UI_TURN_REF.fullmatch(ref) is None for ref in refs)
                            and len(set(refs)) == len(refs))

                def map_check_hold(code: object) -> LocalUISendResult:
                    if code in {
                        "ACCOUNT_UNPROVEN", "DRAFT_PRESENT", "GENERATION_ACTIVE",
                        "PROJECT_AUTH_SURFACE", "TARGET_PAGE_CHANGED", "OUTBOUND_ALREADY_PRESENT",
                    }:
                        return LocalUISendResult(code)
                    return LocalUISendResult("PROJECT_SURFACE_UNVERIFIED")

                if capture_mode:
                    if _attached_browser is None:
                        check_connected()
                    if browser.contexts != [context]:
                        return LocalUISendResult("TARGET_PAGE_CHANGED")
                    before_open()
                    record("T03_OPENING_RESERVED")
                    revalidate()
                    if browser.contexts != [context]:
                        return LocalUISendResult("TARGET_PAGE_CHANGED")
                    record("T03_PRE_OPEN_GUARD_OK")
                    navigation_deadline = None
                    if _fresh_tab is not None:
                        previous_pages = tuple(context.pages)
                        session = browser.new_browser_cdp_session()
                        try:
                            targets = self._project_targets(session)
                            contexts_seen = {
                                info.get("browserContextId") for info in targets.values()
                                if info.get("type") == "page"
                            }
                            if not previous_pages or len(contexts_seen) != 1 or browser.contexts != [context]:
                                return LocalUISendResult("EXACT_CHAT_CONTEXT_AMBIGUOUS")
                            ctx_id, = contexts_seen
                            tgt_id = self._background_blank(session, ctx_id, targets)
                            fresh_target = (ctx_id, tgt_id)
                            _fresh_tab(_FreshProjectTab(*fresh_target))
                            record("T03_FRESH_TAB")
                        finally:
                            with suppress(Exception):
                                session.detach()
                        navigation_deadline = time.monotonic() + _PROJECT_NAVIGATION_MS / 1000
                        page = self._project_target_page(context, previous_pages, fresh_target, navigation_deadline)
                    else:
                        page = context.new_page()
                        record("T03_FRESH_TAB")
                    revalidate()
                    if (page.url != "about:blank"
                            or not any(candidate is page for candidate in context.pages)
                            or browser.contexts != [context]):
                        return LocalUISendResult("TARGET_PAGE_CHANGED")
                    ctx_id, tgt_id, tgt_url = self._cdp_target_info(context, page)
                    if tgt_url != "about:blank" or (
                            fresh_target is not None and fresh_target != (ctx_id, tgt_id)):
                        return LocalUISendResult("TARGET_PAGE_CHANGED")
                    fresh_target = (ctx_id, tgt_id)
                    if _fresh_tab is not None:
                        blank_clock = page.evaluate(_DOCUMENT_CLOCK)
                        if type(blank_clock) not in (float, int) or not 0 < blank_clock < 2**53:
                            return LocalUISendResult("TARGET_PAGE_CHANGED")
                        if (page.url != "about:blank"
                                or not any(candidate is page for candidate in context.pages)
                                or browser.contexts != [context]):
                            return LocalUISendResult("TARGET_PAGE_CHANGED")
                        blank_ctx, blank_tgt, blank_cdp_url = self._cdp_target_info(context, page)
                        if (blank_ctx, blank_tgt) != fresh_target or blank_cdp_url != "about:blank":
                            return LocalUISendResult("TARGET_PAGE_CHANGED")
                        blank_document = hashlib.sha256(
                            f"{blank_ctx}:{blank_tgt}:{float(blank_clock).hex()}".encode("ascii")
                        ).hexdigest()
                        _fresh_tab(_FreshProjectTab(blank_ctx, blank_tgt, blank_document, page, "about:blank"))
                    navigation_ms = _PROJECT_NAVIGATION_MS
                    if navigation_deadline is not None:
                        navigation_ms = int((navigation_deadline - time.monotonic()) * 1000)
                        if navigation_ms <= 0:
                            return LocalUISendResult("PROJECT_CDP_UNAVAILABLE")
                    record("T04_NAVIGATION_BEGIN")
                    try:
                        page.goto(dot_url, wait_until="domcontentloaded", timeout=navigation_ms)
                        record("T04_NAVIGATION_RETURNED")
                    except Exception as exc:
                        if self._classify_navigation_failure(exc, browser) is not None:
                            if _fresh_tab is not None:
                                with suppress(Exception):
                                    if (browser.contexts == [context]
                                            and any(candidate is page for candidate in context.pages)
                                            and page.url == dot_url):
                                        fresh_page = page
                                        nav_identity, _ = dot_witness(page)
                                        if nav_identity not in unavailable_documents:
                                            _fresh_tab(_FreshProjectTab(*fresh_target, nav_identity, page, dot_url))
                            return LocalUISendResult("PROJECT_SURFACE_UNVERIFIED")
                        raise
                    fresh_page = page
                    identity, clock = dot_witness(page)
                    if identity in unavailable_documents:
                        return LocalUISendResult("PROJECT_SURFACE_UNVERIFIED")
                    if _fresh_tab is not None:
                        _fresh_tab(_FreshProjectTab(*fresh_target, identity, page, dot_url))
                    args["documentClock"] = clock
                    check_connected()
                    if dot_witness(page) != (identity, clock):
                        return LocalUISendResult("TARGET_PAGE_CHANGED")
                    snapshot_args = {**args, "snapshotRefs": True}
                    refs = page.evaluate(_DOT_CHECK, snapshot_args)
                    if refs == "SURFACE_UNPROVEN":
                        deadline = time.monotonic() + _PROJECT_READY_SECONDS
                        while refs == "SURFACE_UNPROVEN" and time.monotonic() < deadline:
                            time.sleep(_PROJECT_POLL_SECONDS)
                            check_connected()
                            if dot_witness(page) != (identity, clock):
                                return LocalUISendResult("TARGET_PAGE_CHANGED")
                            refs = page.evaluate(_DOT_CHECK, snapshot_args)
                    if type(refs) is str:
                        return map_check_hold(refs)
                    if not valid_dot_refs(refs):
                        return LocalUISendResult(_DOT_PREFLIGHT_INVENTORY_INVALID)
                    check_connected()
                    if dot_witness(page) != (identity, clock):
                        return LocalUISendResult("TARGET_PAGE_CHANGED")
                    prove_room(page, fresh_target, identity)
                    prior = tuple(sorted(refs))
                    record("T05_COMPOSER_READY")
                    capture(LocalUISurface(identity, clock, prior))
                    return LocalUISendResult("READY", dot_target_sha256=dot_sha256, document=identity)

                # Send mode on the exact newly owned Dot tab.
                page = pinned_page
                identity, clock = dot_witness(page)
                if identity != document or identity in unavailable_documents:
                    return LocalUISendResult("TARGET_PAGE_CHANGED")
                args["documentClock"] = clock

                def guard(*, effect: bool = False) -> None:
                    (revalidate if effect else check_connected)()
                    if dot_witness(page) != (identity, clock):
                        raise ValueError("TARGET_PAGE_CHANGED")
                    if effect:
                        prove_room(page, pinned_target, identity)

                guard()
                prove_room(page, pinned_target, identity)
                current_refs = page.evaluate(_DOT_CHECK, {**args, "snapshotRefs": True})
                if type(current_refs) is str:
                    return map_check_hold(current_refs)
                if not valid_dot_refs(current_refs):
                    return LocalUISendResult("DOT_INVENTORY_RECHECK_INVALID")
                # Remember observed rows for readback, not as a DOM stability gate.
                # Never forget a pre-existing ref when the list virtualizes rows.
                prior_refs = tuple(sorted(set(prior_refs).union(current_refs)))
                if len(prior_refs) > 8192:
                    return LocalUISendResult("DOT_INVENTORY_RECHECK_INVALID")
                args["priorRefs"] = list(prior_refs)
                before_stage(prior_refs)
                guard(effect=True)
                record("T06_INSERT_CALL")
                try:
                    insert_outcome = page.evaluate(_DOT_INSERT, args)
                except Exception:
                    insert_outcome = None
                # INITIAL means the browser returned before focus, selection or writing.
                # Give a briefly remounted history one read-only recheck on this same
                # document, even if the first sample contains competing rows.
                # Persistent ambiguity still holds; mutation requires a clean exact
                # inventory and never follows an exception or later failure.
                if type(insert_outcome) is str and insert_outcome in _DOT_INSERT_INITIAL_HISTORY_RECHECK:
                    time.sleep(_PROJECT_POLL_SECONDS)
                    guard()
                    refreshed_refs = page.evaluate(_DOT_CHECK, {**args, "snapshotRefs": True})
                    # Do not stage against a new unseen row or write the reservation twice.
                    # All admissible rows must already be in the durable prior-ref union.
                    if valid_dot_refs(refreshed_refs) and set(refreshed_refs) <= set(prior_refs):
                        guard(effect=True)
                        try:
                            insert_outcome = page.evaluate(_DOT_INSERT, {**args, "requireKnownPriorRefs": True})
                        except Exception:
                            insert_outcome = None
                if insert_outcome is None:
                    record("T06_INSERT_COMMAND_UNKNOWN")
                    is_connected = getattr(browser, "is_connected", None)
                    if callable(is_connected):
                        try:
                            if is_connected() is False:
                                return LocalUISendResult("PROJECT_CDP_UNAVAILABLE", staged=False)
                        except Exception:
                            pass
                    return LocalUISendResult("DOT_INSERT_COMMAND_UNKNOWN", staged=False)
                if insert_outcome == "DOT_INSERT_STAGED_EXACT":
                    record("T06_INSERTED")
                elif insert_outcome == "DOT_INSERT_STAGED_EXACT_REFOCUSED":
                    record("T06_INSERT_REFOCUSED")
                    record("T06_INSERTED")
                elif type(insert_outcome) is str and insert_outcome in _DOT_INSERT_FAILURE_CODES:
                    record(_DOT_INSERT_FAILURE_STEPS[insert_outcome])
                    return LocalUISendResult(insert_outcome, staged=False)
                else:
                    record("T06_INSERT_COMMAND_UNKNOWN")
                    return LocalUISendResult("DOT_INSERT_COMMAND_UNKNOWN", staged=False)
                try:
                    button = page.wait_for_function(
                        _DOT_NATIVE_BUTTON, arg=args,
                        timeout=_PROJECT_SEND_READY_MS + _PROJECT_NATIVE_READY_GRACE_MS, polling=100,
                    ).as_element()
                except Exception as exc:
                    if not self._is_playwright_timeout(exc):
                        raise
                    try:
                        if dot_witness(page) != (identity, clock):
                            return LocalUISendResult("TARGET_PAGE_CHANGED")
                        status = page.evaluate(_DOT_NATIVE_READY_STATUS, args)
                    except ValueError as err:
                        code = str(err)
                        return LocalUISendResult(code if re.fullmatch(r"[A-Z][A-Z0-9_]{0,95}", code)
                                                 else "PROJECT_CDP_UNAVAILABLE")
                    except Exception:
                        return LocalUISendResult("PROJECT_CDP_UNAVAILABLE")
                    return LocalUISendResult(status if type(status) is str and status in
                                             _PROJECT_SEND_READINESS_FAILURES else "PROJECT_SEND_READY_TIMEOUT")
                if button is None:
                    return LocalUISendResult("SEND_BLOCKED")
                record("T07_SEND_ENABLED")
                guard()
                before_send()
                guard(effect=True)
                if button.evaluate(_DOT_NATIVE_BUTTON_CURRENT, args) is not True:
                    if is_a10_research or is_typed_send:
                        return LocalUISendResult("SEND_BLOCKED")
                    # The reservation is durable, but the click has not been invoked.
                    # A render may replace the handle: sample the same exact draft
                    # and unique current control once, never insert or reserve again.
                    button = page.evaluate_handle(_DOT_NATIVE_BUTTON, args).as_element()
                    guard(effect=True)
                    if button is None or button.evaluate(_DOT_NATIVE_BUTTON_CURRENT, args) is not True:
                        return LocalUISendResult("SEND_BLOCKED")
                # Recheck room custody immediately before the possible Send.
                # Literal account mode retains its existing synchronous button guard.
                prove_room(page, pinned_target, identity)
                if room_mode and button.evaluate(_DOT_NATIVE_BUTTON_CURRENT, args) is not True:
                    return LocalUISendResult("SEND_BLOCKED")
                record("T08_CLICK_CALL")
                possible_send = True
                click_error = None
                click_step = None
                click_deadline = time.monotonic() + _PROJECT_USER_OBSERVE_SECONDS
                _owned_click[1](None if is_a10_research else click_deadline)
                try:
                    button.click(timeout=_PROJECT_NATIVE_CLICK_MS)
                except Exception as exc:
                    click_error, click_step = self._native_click_failure(exc, browser)
                if click_error is None:
                    record("T08_CLICK_RETURNED")
                else:
                    record(click_step)
                    if click_step == "T08_CLICK_DISCONNECTED":
                        return LocalUISendResult("PROJECT_CDP_UNAVAILABLE", staged=True)

                observed = None
                previous = None
                while time.monotonic() < click_deadline:
                    revalidate()
                    obs_identity, obs_clock = dot_witness(page, post_send=True)
                    if (obs_identity, obs_clock) != (identity, clock):
                        raise ValueError("PROJECT_POST_SEND_DOCUMENT_CHANGED")
                    prove_room(page, pinned_target, identity)
                    proof = page.evaluate(_DOT_PROVE, args)
                    if proof == "AMBIGUOUS DOT TURN":
                        raise ValueError("PROJECT_SERVER_ASSOCIATION_AMBIGUOUS")
                    valid = valid_dot_ref(proof)
                    if valid:
                        revalidate()
                        if dot_witness(page, post_send=True) != (identity, clock):
                            raise ValueError("PROJECT_POST_SEND_DOCUMENT_CHANGED")
                        if observed is not None and observed != proof:
                            raise ValueError("PROJECT_SERVER_ASSOCIATION_AMBIGUOUS")
                        observed = proof
                        if proof == previous and time.monotonic() < click_deadline:
                            record("T10_EXACT_USER")
                            if is_a10_research:
                                # Persist verified exact self USER turn witness BEFORE bounded result read.
                                if on_user_turn_witnessed is not None:
                                    on_user_turn_witnessed(proof)
                                return read_stable_dot_final_json(
                                    page,
                                    obs_target=pinned_target,
                                    obs_doc=identity,
                                    obs_clock=clock,
                                    user_ref_pin=proof,
                                    recovered_by_turn_ref=False,
                                    success_code=LOCAL_UI_OWNER_AUTHORIZED_TURN_OBSERVED,
                                    post_send=True,
                                )
                            if is_typed_send:
                                on_user_turn_witnessed(proof)
                            return LocalUISendResult(
                                LOCAL_UI_OWNER_AUTHORIZED_TURN_OBSERVED,
                                staged=True,
                                turn_ref=proof,
                                chat_url=None,
                                dot_target_sha256=dot_sha256,
                                document=identity,
                            )
                    previous = proof if valid else None
                    remaining = click_deadline - time.monotonic()
                    if remaining > 0:
                        time.sleep(min(_PROJECT_POLL_SECONDS, remaining))
                if click_error is not None:
                    return LocalUISendResult(click_error, staged=True)
                return LocalUISendResult("PROJECT_USER_TURN_UNVERIFIED", staged=True)
        except Exception as exc:
            code = str(exc)
            if not isinstance(exc, ValueError) or not re.fullmatch(r"[A-Z][A-Z0-9_]{0,95}", code):
                code = "PROJECT_CDP_UNAVAILABLE"
            return LocalUISendResult(code, staged=possible_send)

    def _registered_ui(self, binding, event_id, marker_digest, revalidate, *,
                       before_stage=None, excluded_refs=None, capture=None, document=None,
                       account_id=None, standby_refs=None) -> LocalUISendResult:
        if (type(binding) is not ResolvedBinding or type(binding.chat_url) is not str
                or not _CHAT.fullmatch(binding.chat_url)
                or binding.cdp_endpoint != "http://127.0.0.1:9444"
                or type(event_id) is not str or not _LOCAL_UI_EVENT.fullmatch(event_id)
                or not _is_windows()):
            return LocalUISendResult("NATIVE_DESKTOP_UNPROVEN")
        if excluded_refs is None and (not self.allow_submit or not self.send_only or self.fixed_check_test):
            return LocalUISendResult("CDP_PROBE_DISABLED")
        if marker_digest is None and (type(account_id) is not str or not account_id):
            return LocalUISendResult("ACCOUNT_UNPROVEN")

        def check_page(page) -> None:
            if marker_digest is None:
                return  # The scoped DOM checks still require the exact account and document.
            args = {"digest": marker_digest}
            if excluded_refs is not None or capture is not None:
                args["strict"] = True
            if page.evaluate(_WH03_COMMITTED_SIGNAL_DOM, args) != "TEST_SIGNAL_MATCH_UNATTESTED":
                raise ValueError("LOCAL_UI_MARKER_UNPROVEN")

        return self._send_ui(binding, _doorbell_text(event_id, self.repository, send_only=True),
                             check_page=check_page, revalidate=revalidate, before_stage=before_stage,
                             excluded_refs=excluded_refs, capture=capture, document=document,
                             account_id=account_id, standby_refs=standby_refs)

    _TRANSIENT_NAV_ERRORS = (
        "net::ERR_TIMED_OUT",
        "net::ERR_CONNECTION_TIMED_OUT",
        "net::ERR_CONNECTION_RESET",
        "net::ERR_CONNECTION_CLOSED",
        "net::ERR_CONNECTION_ABORTED",
        "net::ERR_NETWORK_CHANGED",
        "net::ERR_EMPTY_RESPONSE",
        "net::ERR_HTTP2_PROTOCOL_ERROR",
        "net::ERR_QUIC_PROTOCOL_ERROR",
        "net::ERR_ABORTED",
    )
    _CLOSED_TARGET_ERRORS = (
        "Target page, context or browser has been closed",
        "Target closed",
        "Browser has been closed",
        "Context closed",
    )

    @staticmethod
    def _is_playwright_timeout(exc: Exception) -> bool:
        if isinstance(exc, TimeoutError):
            return True
        try:
            from playwright.sync_api import TimeoutError as playwright_timeout
        except ImportError:
            return False
        return (isinstance(playwright_timeout, type)
                and issubclass(playwright_timeout, BaseException)
                and isinstance(exc, playwright_timeout))

    @classmethod
    def _classify_navigation_failure(cls, exc: Exception, browser) -> str | None:
        is_connected = getattr(browser, "is_connected", None)
        if callable(is_connected):
            try:
                if is_connected() is False:
                    return None
            except Exception:
                pass
        if cls._is_playwright_timeout(exc):
            return "timeout"
        try:
            from playwright.sync_api import Error as playwright_error
        except ImportError:
            playwright_error = None
        if (isinstance(playwright_error, type) and issubclass(playwright_error, BaseException)
                and isinstance(exc, playwright_error)):
            try:
                detail = str(exc)
            except Exception:
                detail = ""
            if any(closed in detail for closed in cls._CLOSED_TARGET_ERRORS):
                return None
            if any(token in detail for token in cls._TRANSIENT_NAV_ERRORS):
                return "transient"
        return None

    @staticmethod
    def _native_click_failure(exc: Exception, browser) -> tuple[str, str]:
        is_connected = getattr(browser, "is_connected", None)
        if callable(is_connected):
            try:
                if is_connected() is False:
                    return "PROJECT_CDP_UNAVAILABLE", "T08_CLICK_DISCONNECTED"
            except Exception:
                pass
        try:
            from playwright.sync_api import TimeoutError as playwright_timeout
        except ImportError:
            playwright_timeout = None
        if isinstance(exc, TimeoutError) or (
                isinstance(playwright_timeout, type) and issubclass(playwright_timeout, BaseException)
                and isinstance(exc, playwright_timeout)):
            return "PROJECT_NATIVE_CLICK_TIMEOUT", "T08_CLICK_TIMEOUT"
        try:
            from playwright.sync_api import Error as playwright_error
        except ImportError:
            playwright_error = None
        if (isinstance(playwright_error, type) and issubclass(playwright_error, BaseException)
                and isinstance(exc, playwright_error)):
            try:
                detail = str(exc)
            except Exception:
                detail = ""
            if "Element is not attached to the DOM" in detail:
                return "PROJECT_NATIVE_CLICK_ELEMENT_DETACHED", "T08_CLICK_ELEMENT_DETACHED"
        return "PROJECT_NATIVE_CLICK_ERROR", "T08_CLICK_ERROR"

    @staticmethod
    def _cdp_target_info(context, page, *, post_send=False) -> tuple[str, str, str | None]:
        try:
            session = context.new_cdp_session(page)
            try:
                result = session.send("Target.getTargetInfo")
                if not post_send:
                    info = result["targetInfo"]
            finally:
                session.detach()
        except Exception as exc:
            if post_send:
                raise ValueError("PROJECT_CDP_UNAVAILABLE") from exc
            raise
        if post_send:
            info = result.get("targetInfo") if type(result) is dict else None
            if type(info) is not dict:
                raise ValueError("EXACT_CHAT_CDP_TARGET_UNPROVEN")
        target, context_id = info.get("targetId"), info.get("browserContextId")
        if (info.get("type") != "page" or any(type(ref) is not str or
                not re.fullmatch(r"[a-fA-F0-9]{32}", ref) for ref in (target, context_id))):
            raise ValueError("EXACT_CHAT_CDP_TARGET_UNPROVEN")
        url = info.get("url")
        return context_id, target, url if type(url) is str else None

    @staticmethod
    def _surface_identity(context, page, clock: float, *, post_send=False) -> tuple[str, str | None]:
        context_id, target, url = LocalChromeDoorbellAdapter._cdp_target_info(context, page, post_send=post_send)
        commitment = hashlib.sha256(f"{context_id}:{target}:{float(clock).hex()}".encode("ascii")).hexdigest()
        return commitment, url

    @staticmethod
    def _surface_commitment(context, page, clock: float, *, expected_url: str | None = None) -> str:
        commitment, url = LocalChromeDoorbellAdapter._surface_identity(context, page, clock)
        if expected_url is not None and url != expected_url:
            raise ValueError("EXACT_CHAT_CDP_TARGET_UNPROVEN")
        return commitment

    @staticmethod
    def _project_targets(session):
        result = session.send("Target.getTargets")
        infos = result.get("targetInfos") if type(result) is dict else None
        if type(infos) is not list or any(type(info) is not dict or
                type(info.get("targetId")) is not str or not info["targetId"] for info in infos):
            raise ValueError("EXACT_CHAT_CDP_TARGET_UNPROVEN")
        targets = {info["targetId"]: info for info in infos}
        if len(targets) != len(infos):
            raise ValueError("EXACT_CHAT_CDP_TARGET_UNPROVEN")
        return targets

    @staticmethod
    def _background_blank(session, context_id, targets):
        # connect_over_cdp attaches to the default profile. Chrome reports its
        # ID on page targets, but createTarget selects it by omitting the ID.
        contexts = session.send("Target.getBrowserContexts")
        if (type(context_id) is not str or not re.fullmatch(r"[a-fA-F0-9]{32}", context_id)
                or type(contexts) is not dict or contexts.get("browserContextIds") != []
                or {info.get("browserContextId") for info in targets.values()
                    if info.get("type") == "page"} != {context_id}):
            raise ValueError("EXACT_CHAT_CONTEXT_AMBIGUOUS")
        receipt = session.send("Target.createTarget", {"url": "about:blank", "background": True})
        if (type(receipt) is not dict or set(receipt) != {"targetId"}
                or type(receipt["targetId"]) is not str
                or not re.fullmatch(r"[a-fA-F0-9]{32}", receipt["targetId"])
                or receipt["targetId"] in targets):
            raise ValueError("EXACT_CHAT_CDP_TARGET_UNPROVEN")
        return receipt["targetId"]

    def _project_target_page(self, context, previous, target, deadline):
        # CDP calls also pump Playwright events. Rescan before waiting in
        # case our page arrived while identifying an unrelated new tab.
        seen = list(previous)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ValueError("PROJECT_CDP_UNAVAILABLE")
            candidate = next((page for page in context.pages if all(page is not old for old in seen)), None)
            if candidate is None:
                context.wait_for_event("page", timeout=remaining * 1000)
                continue
            seen.append(candidate)
            if self._cdp_target_info(context, candidate)[:2] == target:
                return candidate

    def _cleanup_project_tab(self, *, binding: ResolvedBinding, browser, tab: _FreshProjectTab,
                             revalidate: Callable[[], bool],
                             note_step: Callable[[str], None] | None = None,
                             check_pulse_draft: bool = False,
                             dot_expected_url: str | None = None,
                             dot_expected_sha256: str | None = None,
                             check_dot_draft: bool = False,
                             allow_dot_blank: bool = False) -> str:
        """Close the exact owned target using the delivery connection."""

        def record(step: str) -> None:
            if note_step is not None:
                with suppress(Exception):
                    note_step(step)
        if (not self.allow_submit or not _is_windows() or binding.cdp_endpoint != "http://127.0.0.1:9444"):
            return "RETIRED"

        dot_cleanup = (dot_expected_url is not None or dot_expected_sha256 is not None
                       or check_dot_draft or allow_dot_blank)
        if dot_cleanup:
            try:
                dot_sha256 = _validate_dot_target_url(dot_expected_url, expected_sha256=dot_expected_sha256)
            except ValueError:
                return "WAIT_BROWSER"
            allowed_dot_urls = ("about:blank", dot_expected_url) if allow_dot_blank else (dot_expected_url,)
            if (tab.page is None
                    or type(tab.document) is not str or not re.fullmatch(r"[0-9a-f]{64}", tab.document)
                    or type(tab.expected_url) is not str or tab.expected_url not in allowed_dot_urls):
                return "WAIT_BROWSER"
            expected_url = tab.expected_url
        else:
            dot_sha256 = None
            expected_url = None

        target = (tab.context_id, tab.target_id)
        if any(type(ref) is not str or not re.fullmatch(r"[a-fA-F0-9]{32}", ref) for ref in target):
            return "WAIT_BROWSER"
        try:
            if not revalidate():
                return "RETIRED"
            contexts = [context for context in browser.contexts
                        if tab.page is None or any(page is tab.page for page in context.pages)]
            if len(contexts) != 1 or (dot_cleanup and len(browser.contexts) != 1):
                return "WAIT_BROWSER"
            context = contexts[0]

            def owned_target():
                connected = getattr(browser, "is_connected", None)
                if callable(connected) and connected() is not True:
                    return False
                if not any(candidate is context for candidate in browser.contexts):
                    return False
                if dot_cleanup and browser.contexts != [context]:
                    return False
                if tab.page is None:
                    return not check_pulse_draft and not dot_cleanup and tab.document is None and browser.contexts == [context]
                if not any(page is tab.page for page in context.pages):
                    return False
                context_id, target_id, cdp_url = self._cdp_target_info(context, tab.page)
                if (context_id, target_id) != target:
                    return False
                if dot_cleanup:
                    if tab.page.url != expected_url or cdp_url != expected_url:
                        return False
                    if expected_url != "about:blank" and (
                        hashlib.sha256(cdp_url.encode("utf-8")).hexdigest() != dot_sha256
                        or hashlib.sha256(tab.page.url.encode("utf-8")).hexdigest() != dot_sha256
                    ):
                        return False
                    clock = tab.page.evaluate(_DOCUMENT_CLOCK)
                    if type(clock) not in (int, float) or not 0 < clock < 2**53:
                        return False
                    if hashlib.sha256(
                        f"{context_id}:{target_id}:{float(clock).hex()}".encode("ascii")
                    ).hexdigest() != tab.document:
                        return False
                    if expected_url == "about:blank":
                        if tab.page.evaluate(_DOT_CLEANUP_BLANK_SAFE, {"documentClock": clock}) is not True:
                            return False
                    elif check_dot_draft:
                        draft = tab.page.evaluate(_DOT_DRAFT_PRESENT, {
                            **_ARGS,
                            "url": expected_url,
                            "documentClock": clock,
                            "project": False,
                            "dotTarget": True,
                            "nativeProjectSend": True,
                        })
                        if draft == "TARGET_PAGE_CHANGED":
                            return False
                        if draft is True:
                            return "WAIT_DRAFT"
                        if draft is not False:
                            raise ValueError("DOT_DRAFT_CHECK_UNPROVEN")
                    recheck_ctx, recheck_tgt, recheck_url = self._cdp_target_info(context, tab.page)
                    if (browser.contexts != [context]
                            or not any(page is tab.page for page in context.pages)
                            or tab.page.url != expected_url
                            or (recheck_ctx, recheck_tgt, recheck_url) != (tab.context_id, tab.target_id, expected_url)
                            or tab.page.evaluate(_DOCUMENT_CLOCK) != clock):
                        return False
                    return True
                if check_pulse_draft:
                    clock = tab.page.evaluate(_DOCUMENT_CLOCK)
                    return (type(clock) in (int, float) and 0 < clock < 2**53
                            and hashlib.sha256(f"{context_id}:{target_id}:{float(clock).hex()}".encode("ascii"))
                            .hexdigest() == tab.document)
                return True

            owned = owned_target()
            if owned is not True:
                return owned if owned == "WAIT_DRAFT" else "WAIT_BROWSER"
            if check_pulse_draft and _project_draft_present(tab.page):
                return "WAIT_DRAFT"

            session = browser.new_browser_cdp_session()
            try:
                def live_targets():
                    targets = self._project_targets(session)
                    return targets, {
                        key for key, info in targets.items()
                        if info.get("type") == "page" and info.get("browserContextId") == tab.context_id
                        and re.fullmatch(r"[a-fA-F0-9]{32}", key)
                    }

                def dot_target_url_ok(targets) -> bool:
                    if not dot_cleanup:
                        return True
                    info = targets.get(tab.target_id)
                    if type(info) is not dict:
                        return False
                    listed_url = info.get("url")
                    return listed_url is None or listed_url == expected_url

                # Verify only our target and the existence of a surviving live page.
                # A stale Playwright pages list must not close the last real tab.
                targets, pages = live_targets()
                if tab.target_id not in pages or not dot_target_url_ok(targets):
                    return "WAIT_BROWSER"
                if not pages - {tab.target_id}:
                    try:
                        blank_target = self._background_blank(session, tab.context_id, targets)
                    except Exception:
                        return "WAIT_BROWSER"
                    owned = owned_target()
                    if owned is not True:
                        return owned if owned == "WAIT_DRAFT" else "WAIT_BROWSER"
                    targets, pages = live_targets()
                    if tab.target_id not in pages or blank_target not in pages or not dot_target_url_ok(targets):
                        return "WAIT_BROWSER"
                # Recheck connected custody and exact target after any survivor creation.
                if not revalidate():
                    return "RETIRED"
                # Guard checks can outlive a survivor. Never close if it vanished.
                targets, pages = live_targets()
                if tab.target_id not in pages or not pages - {tab.target_id} or not dot_target_url_ok(targets):
                    return "WAIT_BROWSER"
                owned = owned_target()
                if owned is not True:
                    return owned if owned == "WAIT_DRAFT" else "WAIT_BROWSER"
                if check_pulse_draft and _project_draft_present(tab.page):
                    return "WAIT_DRAFT"
                record("T13_CLOSE_CALL")
                try:
                    result = session.send("Target.closeTarget", {"targetId": tab.target_id})
                    if type(result) is dict and result.get("success") is False:
                        record("T14_CLOSE_REJECTED")
                        return "CLOSE_UNKNOWN"
                    record("T14_CLOSE_ACK" if type(result) is dict and result.get("success") is True
                           else "T14_CLOSE_ACK_UNKNOWN")
                except Exception:
                    record("T14_CLOSE_ACK_UNKNOWN")  # The request may have reached Chrome.
                try:
                    deadline = time.monotonic() + 1.0
                    while True:
                        targets, remaining = live_targets()
                        if getattr(browser, "is_connected", lambda: True)() is not True:
                            raise ValueError("PROJECT_CDP_UNAVAILABLE")
                        left = deadline - time.monotonic()
                        if (tab.target_id not in targets and remaining) or left <= 0:
                            break
                        time.sleep(min(_PROJECT_POLL_SECONDS, left))
                        if time.monotonic() >= deadline:
                            break
                    record("T15_TARGET_ABSENT" if tab.target_id not in targets else "T15_TARGET_PRESENT")
                    record("T16_SURVIVOR_OBSERVED" if remaining - {tab.target_id}
                           else "T16_SURVIVOR_UNVERIFIED")
                    if tab.target_id not in targets and remaining and left >= 0:
                        return "CLOSED"
                except Exception:
                    record("T15_CLOSE_READBACK_FAILED")
                return "CLOSE_UNKNOWN"
            finally:
                with suppress(Exception):
                    session.detach()
        except Exception:
            return "PROBE_ERROR"

    def _send_ui(self, binding: ResolvedBinding, doorbell: str, *,
                 check_page=None, revalidate=None, before_stage=None,
                 excluded_refs=None, capture=None, document=None, account_id=None, standby_refs=None) -> LocalUISendResult:
        args = {**_ARGS, "url": binding.chat_url, "text": doorbell}
        if account_id is not None:
            args["account_id"] = account_id
        if standby_refs is not None:
            args["standbyRefs"] = list(standby_refs)
        scoped = check_page is not None
        # Timer polling keeps the scoped checks usable on an unfocused tab.
        polling = {"polling": 100} if scoped else {}
        stage = "CHECK"
        try:
            inventory = self.inventory._browser if scoped else self.inventory.pages
            with inventory(binding.cdp_endpoint) as attached:
                if scoped:
                    if len(attached.contexts) != 1:
                        return LocalUISendResult("EXACT_CHAT_CONTEXT_AMBIGUOUS")
                    context = attached.contexts[0]

                def candidates():
                    pages = context.pages if scoped else attached
                    return [candidate for candidate in pages if isinstance(candidate.url, str)
                            and candidate.url.rstrip("/") == binding.chat_url]

                matching = candidates()
                if len(matching) != 1:
                    return LocalUISendResult("EXACT_CHAT_TAB_NOT_FOUND" if not matching
                                             else "AMBIGUOUS_CHAT_TARGETS")
                page = matching[0]
                if excluded_refs is None and capture is None:
                    page.set_default_timeout(3000)
                if scoped:
                    clock = page.evaluate(_DOCUMENT_CLOCK)
                    if type(clock) not in (int, float) or not 0 < clock < 2**53:
                        return LocalUISendResult("TARGET_PAGE_CHANGED")
                    args["documentClock"] = clock

                def stable_page():
                    if page.url.rstrip("/") != binding.chat_url:
                        raise ValueError("TARGET_PAGE_CHANGED")
                    if scoped:
                        current_contexts = list(attached.contexts)
                        current_tabs = candidates()
                        if (page.url != binding.chat_url or len(current_contexts) != 1
                                or current_contexts[0] is not context or len(current_tabs) != 1
                                or current_tabs[0] is not page or page.evaluate(_DOCUMENT_CLOCK) != clock):
                            raise ValueError("TARGET_PAGE_CHANGED")
                        if (document is not None and excluded_refs is None
                                and self._surface_commitment(context, page, clock) != document):
                            raise ValueError("TARGET_PAGE_CHANGED")

                def guard():
                    if scoped:
                        stable_page()
                        check_page(page)
                        revalidate()
                    stable_page()

                if excluded_refs is not None:
                    current_surface = self._surface_commitment(context, page, clock)
                    if document is not None and current_surface != document:
                        return LocalUISendResult("TARGET_PAGE_CHANGED")
                    guard()
                    ref = page.evaluate(_EXISTING_USER_TURN, {**args, "priorRefs": excluded_refs})
                    guard()
                    if self._surface_commitment(context, page, clock) != current_surface:
                        return LocalUISendResult("TARGET_PAGE_CHANGED")
                    stable_page()
                    if type(ref) is not str or not _UI_TURN_REF.fullmatch(ref) or ref in excluded_refs:
                        return LocalUISendResult("EXISTING_USER_TURN_UNPROVEN")
                    return LocalUISendResult(LOCAL_UI_EXISTING_TURN_RECONCILED, turn_ref=ref)

                result = page.evaluate(_CHECK, args)
                if result != "READY":
                    code = result if result in {
                        "TARGET_PAGE_CHANGED", "SURFACE_UNPROVEN", "GENERATION_ACTIVE",
                        "DRAFT_PRESENT", "OUTBOUND_ALREADY_PRESENT", "ACCOUNT_UNPROVEN",
                    } else "SURFACE_UNPROVEN"
                    return LocalUISendResult(code)
                if capture is not None and page.evaluate(_AGY_SURFACE_READY, args) is not True:
                    return LocalUISendResult("SURFACE_UNPROVEN")
                guard()
                if scoped:
                    surface = self._surface_commitment(context, page, clock)
                    refs = page.evaluate(_PRE_STAGE_REFS, args)
                    if (type(refs) is not list or len(refs) > 8192 or
                            any(type(ref) is not str or not _UI_TURN_REF.fullmatch(ref) for ref in refs)):
                        return LocalUISendResult("EXACT_CHAT_TURN_INVENTORY_UNPROVEN")
                    if capture is not None:
                        guard()
                        if self._surface_commitment(context, page, clock) != surface:
                            return LocalUISendResult("TARGET_PAGE_CHANGED")
                        capture(LocalUISurface(surface, clock, tuple(sorted(set(refs)))))
                        return LocalUISendResult("READY")
                    before_stage(surface, sorted(set(refs)))
                    guard()
                stage = "INSERT"
                if page.evaluate(_INSERT, args) is not True:
                    return LocalUISendResult("INSERT_BLOCKED", staged=True)
                try:
                    page.wait_for_function(_READY, arg=args, timeout=3000, **polling)
                except Exception:
                    return LocalUISendResult("INSERT_BLOCKED", staged=True)
                if page.url.rstrip("/") != binding.chat_url or page.evaluate(_READY, args) is not True:
                    return LocalUISendResult("SEND_BLOCKED", staged=True)
                if scoped:
                    guard()
                stage = "CLICK"
                click = page.evaluate(_CLICK, args)
                if scoped:
                    refs = click
                    if (type(refs) is not list or len(refs) > 8192
                            or any(type(ref) is not str or not _UI_TURN_REF.fullmatch(ref) for ref in refs)):
                        return LocalUISendResult("SEND_BLOCKED", staged=True)
                    args["priorRefs"] = refs
                elif click is not True:
                    return LocalUISendResult("SEND_BLOCKED", staged=True)
                try:
                    page.wait_for_function(_PROVE, arg=args, timeout=5000, **polling)
                except Exception:
                    return LocalUISendResult("SUBMISSION_UNPROVEN", staged=True)
                guard()
                proof = page.evaluate(_PROVE, args)
                if scoped:
                    if type(proof) is not str or not _UI_TURN_REF.fullmatch(proof) or proof in refs:
                        return LocalUISendResult("SUBMISSION_UNPROVEN", staged=True)
                    stable_page()
                    return LocalUISendResult(LOCAL_UI_OWNER_AUTHORIZED_TURN_OBSERVED, staged=True, turn_ref=proof)
                if proof is not True:
                    return LocalUISendResult("SUBMISSION_UNPROVEN", staged=True)
                return LocalUISendResult("UI_USER_TURN_OBSERVED", staged=True)
        except ImportError:
            if not scoped or stage == "CHECK":
                return LocalUISendResult("CDP_UNAVAILABLE")
        except Exception as exc:
            if scoped and isinstance(exc, ValueError) and re.fullmatch(r"[A-Z][A-Z0-9_]{0,95}", str(exc)):
                return LocalUISendResult(str(exc), staged=stage != "CHECK")
            if stage == "CHECK":
                return LocalUISendResult("CDP_UNAVAILABLE")
        return LocalUISendResult("SUBMISSION_UNPROVEN" if stage == "CLICK" else "INSERT_BLOCKED",
                                 staged=True)


class LocalChromeObserverAdapter:
    """Bounded, truly read-only Chrome CDP 127.0.0.1:9444 observer adapter.

    Implements TrustedPrivateBrowserObserver for source-merged WakeHub F1A.
    Disconnects Playwright client only. Never launches, opens tabs, navigates,
    types, clicks, sends, or alters user session state.
    """
    is_local_chrome_observer = True

    def __init__(self, *,
                 inventory: BrowserInventory | None = None,
                 enrolled_origin: PrivateOriginSnapshot | None = None,
                 scope_witness: Callable[..., bool] | CompleteSearchDomainWitness | None = None,
                 enrolled_chats: tuple[str, ...] | list[str] | set[str] | None = None,
                 native_authority: bool = False,
                 native_evidence_consumer: VerifiedNativeOriginEvidenceConsumer | None = None,
                 profile_id: str | None = None,
                 account_id: str | None = None,
                 session_id: str | None = None,
                 login_id: str | None = None):
        self.inventory = inventory or _PlaywrightInventory()
        if enrolled_origin is not None:
            if not _valid_origin(enrolled_origin):
                raise OriginError("UNVERIFIED_ORIGIN")
        self.enrolled_origin = enrolled_origin
        self.scope_witness = scope_witness
        self.enrolled_chats = tuple(enrolled_chats) if enrolled_chats is not None else None
        self.native_authority = native_authority is True
        self.native_evidence_consumer = native_evidence_consumer
        self.profile_id = profile_id
        self.account_id = account_id
        self.session_id = session_id
        self.login_id = login_id
        self._used_nonces: set[str] = set()
        self._captured_requests: dict[str, PrivateOriginSnapshot] = {}

    def __repr__(self) -> str:
        return "LocalChromeObserverAdapter(<private>)"

    @contextmanager
    def _browser_pages(self, endpoint: str):
        if hasattr(self.inventory, "contexts"):
            with self.inventory.contexts(endpoint) as contexts:
                if len(contexts) != 1:
                    raise OriginError("SEARCH_COVERAGE_UNPROVEN")
                ctx_pages = list(contexts[0].pages)
                if not ctx_pages:
                    raise OriginError("SEARCH_COVERAGE_UNPROVEN")
                yield ctx_pages
        elif hasattr(self.inventory, "pages"):
            with self.inventory.pages(endpoint) as pages:
                p_list = list(pages)
                if not p_list:
                    raise OriginError("SEARCH_COVERAGE_UNPROVEN")
                yield p_list
        else:
            raise OriginError("SEARCH_COVERAGE_UNPROVEN")

    def capture_origin(self, *, request_id: str,
                       binding: ResolvedBinding) -> PrivateOriginSnapshot:
        """Capture and prove the explicitly supplied opened route and session."""
        if not _is_windows():
            raise OriginError("SEARCH_COVERAGE_UNPROVEN")
        if not _private_id(request_id):
            raise OriginError("RENDEZVOUS_INPUT_INVALID")
        if (type(binding) is not ResolvedBinding or
                not _private_id(binding.route_id) or
                type(binding.generation) is not int or binding.generation < 1 or
                type(binding.chat_url) is not str or _CHAT.fullmatch(binding.chat_url) is None or
                not _endpoint(binding.cdp_endpoint) or
                urlsplit(binding.cdp_endpoint).port != 9444):
            raise OriginError("RENDEZVOUS_ORIGIN_INVALID")

        if self.enrolled_origin is None:
            raise OriginError("UNVERIFIED_ORIGIN")
        if (self.enrolled_origin.route_id != binding.route_id or
                self.enrolled_origin.generation != binding.generation or
                self.enrolled_origin.chat_url != binding.chat_url or
                self.enrolled_origin.cdp_endpoint != binding.cdp_endpoint):
            raise OriginError("RENDEZVOUS_ORIGIN_INVALID")

        pid = self.enrolled_origin.profile_id
        aid = self.enrolled_origin.account_id
        sid = self.enrolled_origin.session_id
        lid = self.enrolled_origin.login_id

        try:
            with self._browser_pages(binding.cdp_endpoint) as pages:
                matching = [p for p in pages
                            if isinstance(getattr(p, "url", None), str) and
                            p.url.rstrip("/") == binding.chat_url]
                if len(matching) != 1:
                    raise OriginError("SEARCH_COVERAGE_UNPROVEN" if len(matching) > 1
                                     else "RENDEZVOUS_ORIGIN_INVALID")
                page = matching[0]
                if hasattr(page, "set_default_timeout"):
                    page.set_default_timeout(3000)
                args = {**_ARGS, "url": binding.chat_url,
                        "profile_id": pid, "account_id": aid}
                result = page.evaluate(_OBSERVER_CHECK, args)
                if result == "PROFILE_UNPROVEN":
                    raise OriginError("PROFILE_UNPROVEN")
                if result == "PROFILE_MISMATCH":
                    raise OriginError("PROFILE_MISMATCH")
                if result == "ACCOUNT_UNPROVEN":
                    raise OriginError("ACCOUNT_UNPROVEN")
                if result == "ACCOUNT_MISMATCH":
                    raise OriginError("ACCOUNT_MISMATCH")
                if result != "READY":
                    raise OriginError("RENDEZVOUS_ORIGIN_INVALID")
                if getattr(page, "url", "").rstrip("/") != binding.chat_url:
                    raise OriginError("RENDEZVOUS_ORIGIN_INVALID")
        except OriginError:
            raise
        except Exception:
            raise OriginError("SEARCH_COVERAGE_UNPROVEN") from None

        snapshot = PrivateOriginSnapshot(
            route_id=binding.route_id,
            generation=binding.generation,
            chat_url=binding.chat_url,
            cdp_endpoint=binding.cdp_endpoint,
            profile_id=pid,
            account_id=aid,
            session_id=sid,
            login_id=lid,
        )
        if not _valid_origin(snapshot):
            raise OriginError("RENDEZVOUS_ORIGIN_INVALID")
        self._captured_requests[request_id] = snapshot
        return snapshot

    def search_and_reprove(self, emission: RendezvousEmission, *,
                           nonce: str) -> RendezvousObservation:
        """Enumerate all complete marker occurrences across search domain and reprove origin."""
        if not _is_windows():
            raise OriginError("SEARCH_COVERAGE_UNPROVEN")
        if (type(emission) is not RendezvousEmission or
                not _private_id(emission.request_id) or
                type(emission.marker) is not str or not _MARKER.fullmatch(emission.marker) or
                type(emission.marker_digest) is not str or
                hashlib.sha256(emission.marker.encode("ascii")).hexdigest() != emission.marker_digest or
                not _valid_origin(emission.origin)):
            raise OriginError("RENDEZVOUS_OBSERVATION_INVALID")
        if urlsplit(emission.origin.cdp_endpoint).port != 9444:
            raise OriginError("SEARCH_COVERAGE_UNPROVEN")
        if type(nonce) is not str or len(nonce) < 16:
            raise OriginError("RENDEZVOUS_OBSERVATION_INVALID")

        if self.enrolled_origin is None:
            raise OriginError("UNVERIFIED_ORIGIN")
        if self.enrolled_origin != emission.origin:
            raise OriginError("RENDEZVOUS_ORIGIN_MISMATCH")

        if self._captured_requests.get(emission.request_id) != emission.origin:
            raise OriginError("RENDEZVOUS_ORIGIN_MISMATCH")

        if self.native_authority:
            raise OriginError("SEARCH_COVERAGE_UNPROVEN")

        if nonce in self._used_nonces:
            raise OriginError("RENDEZVOUS_REPLAY")
        self._used_nonces.add(nonce)

        hits: list[RendezvousHit] = []
        try:
            with self._browser_pages(emission.origin.cdp_endpoint) as pages:
                if not pages:
                    raise OriginError("SEARCH_COVERAGE_UNPROVEN")

                observed_urls = tuple(
                    p.url.rstrip("/") for p in pages
                    if isinstance(getattr(p, "url", None), str)
                )

                if self.scope_witness is not None:
                    if hasattr(self.scope_witness, "is_search_scope_complete"):
                        try:
                            scope_ok = self.scope_witness.is_search_scope_complete(
                                origin=emission.origin, observed_urls=observed_urls, nonce=nonce
                            )
                        except Exception:
                            scope_ok = False
                    elif callable(self.scope_witness):
                        try:
                            scope_ok = self.scope_witness(observed_urls, emission.origin)
                        except TypeError:
                            scope_ok = self.scope_witness(observed_urls)
                    else:
                        scope_ok = False
                    if not scope_ok:
                        raise OriginError("SEARCH_COVERAGE_UNPROVEN")
                elif self.enrolled_chats is not None:
                    if not all(chat.rstrip("/") in observed_urls for chat in self.enrolled_chats):
                        raise OriginError("SEARCH_COVERAGE_UNPROVEN")
                else:
                    raise OriginError("SEARCH_COVERAGE_UNPROVEN")

                search_args = {"marker": emission.marker}
                for page in pages:
                    if hasattr(page, "set_default_timeout"):
                        page.set_default_timeout(3000)
                    try:
                        raw = page.evaluate(_SEARCH_MARKER, search_args)
                    except Exception:
                        raise OriginError("SEARCH_COVERAGE_UNPROVEN") from None
                    if type(raw) is not dict or "matches" not in raw or type(raw["matches"]) is not list:
                        raise OriginError("SEARCH_COVERAGE_UNPROVEN")
                    # Count copied marker as ambiguity/HOLD without fabricating valid user message
                    if raw.get("ambiguous") or raw.get("total", 0) > len(raw["matches"]):
                        raise OriginError("RENDEZVOUS_SEARCH_NOT_UNIQUE")
                    for m in raw["matches"]:
                        if type(m) is not dict or "message_id" not in m or not _private_id(m["message_id"]):
                            raise OriginError("RENDEZVOUS_OBSERVATION_INVALID")
                        p_url = getattr(page, "url", "")
                        if p_url.rstrip("/") == emission.origin.chat_url:
                            hit_origin = emission.origin
                        else:
                            hit_origin = replace(emission.origin, chat_url=p_url.rstrip("/"))
                        hits.append(RendezvousHit(
                            marker=emission.marker,
                            origin=hit_origin,
                            message_id=m["message_id"],
                        ))

                if len(hits) == 1:
                    matching = [p for p in pages
                                if isinstance(getattr(p, "url", None), str) and
                                p.url.rstrip("/") == emission.origin.chat_url]
                    if len(matching) != 1:
                        raise OriginError("RENDEZVOUS_ORIGIN_INVALID")
                    chat_page = matching[0]
                    if hasattr(chat_page, "set_default_timeout"):
                        chat_page.set_default_timeout(3000)
                    check_args = {**_ARGS, "url": emission.origin.chat_url,
                                  "profile_id": emission.origin.profile_id,
                                  "account_id": emission.origin.account_id}
                    res = chat_page.evaluate(_OBSERVER_CHECK, check_args)
                    if res == "PROFILE_UNPROVEN":
                        raise OriginError("PROFILE_UNPROVEN")
                    if res == "PROFILE_MISMATCH":
                        raise OriginError("PROFILE_MISMATCH")
                    if res == "ACCOUNT_UNPROVEN":
                        raise OriginError("ACCOUNT_UNPROVEN")
                    if res == "ACCOUNT_MISMATCH":
                        raise OriginError("ACCOUNT_MISMATCH")
                    if res != "READY":
                        raise OriginError("RENDEZVOUS_ORIGIN_INVALID")
                    if getattr(chat_page, "url", "").rstrip("/") != emission.origin.chat_url:
                        raise OriginError("RENDEZVOUS_ORIGIN_INVALID")
        except OriginError:
            raise
        except Exception:
            raise OriginError("SEARCH_COVERAGE_UNPROVEN") from None

        return RendezvousObservation(
            request_id=emission.request_id,
            marker_digest=emission.marker_digest,
            nonce=nonce,
            hits=tuple(hits),
            opened_origin=emission.origin,
        )


LocalChromeBrowserObserver = LocalChromeObserverAdapter
LocalChromePrivateObserver = LocalChromeObserverAdapter
ChromeCdpObserverAdapter = LocalChromeObserverAdapter

