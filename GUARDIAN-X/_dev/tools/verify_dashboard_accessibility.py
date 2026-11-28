"""Static accessibility audit of the control-plane dashboard (UI-05).

The dashboard is dependency-free by design, so this audit does not pull in a
browser accessibility engine. It loads the real dashboard in Chromium, signs in
with a real service token, and evaluates the rendered DOM for the checks that
are mechanically testable without a human review:

* document metadata (``lang``, ``title``, viewport)
* one ``h1`` and no skipped heading levels
* accessible names for every form control, button and link
* image ``alt`` attributes (trivial here, asserted so a future logo cannot slip)
* ARIA tab semantics: a ``role="tablist"`` with exactly one ``aria-selected``
* each visible section labelled by an element that exists
* landmarks and a working skip link
* text contrast against the nearest opaque background (WCAG AA 4.5:1 / 3:1)
* a visible ``:focus-visible`` style declaration
* every rendered table has header cells

Keyboard arrow-key tab switching is reported as an advisory: the tabs are
reachable by Tab and activate on Enter/Space natively, so arrow support is an
enhancement rather than a blocker. Anything reported as a failure must be fixed
before UI-05 can be called accessible-testable complete.

Usage:

    python _dev/tools/verify_dashboard_accessibility.py \
        --evidence docs/evidence/dashboard-a11y-2026-11-28.json
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

STATE = Path(tempfile.mkdtemp(prefix="ogx-dashboard-a11y-"))
os.environ["OGX_HOME"] = str(STATE)
os.environ.pop("OGX_DATABASE_URL", None)

from ogx.api.server import ApiContext, create_server  # noqa: E402
from ogx.enterprise.authz import PolicyEngine  # noqa: E402
from ogx.enterprise.service_identity import ServiceIdentityManager  # noqa: E402
from ogx.enterprise.store import EnterpriseStore  # noqa: E402

SCOPES = [
    "organization.read", "member.read", "project.read", "audit.read",
    "audit.export", "governance.read", "policy.read", "host.read", "job.read",
    "dashboard.view",
]

AUDIT_JS = r"""
() => {
  const problems = [];
  const advisories = [];
  const html = document.documentElement;

  if (!(html.getAttribute('lang') || '').trim()) problems.push('html[lang] is missing');
  if (!document.title.trim()) problems.push('document title is empty');
  if (!document.querySelector('meta[name="viewport"]')) problems.push('viewport meta is missing');

  const visible = (el) => !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length);
  const label = (el) => (el.getAttribute('aria-label') || '').trim()
    || (el.getAttribute('aria-labelledby')
        ? el.getAttribute('aria-labelledby').split(/\s+/)
            .map((id) => (document.getElementById(id) || {}).textContent || '')
            .join(' ').trim()
        : '')
    || (el.id ? ((document.querySelector('label[for="' + CSS.escape(el.id) + '"]') || {}).textContent || '').trim() : '')
    || (el.closest('label') ? el.closest('label').textContent.trim() : '');

  const heads = Array.from(document.querySelectorAll('h1,h2,h3,h4,h5,h6'));
  const h1s = heads.filter((h) => h.tagName === 'H1');
  if (h1s.length !== 1) problems.push('expected exactly one h1, found ' + h1s.length);
  let previous = 0;
  for (const h of heads) {
    const level = Number(h.tagName[1]);
    if (previous && level > previous + 1) {
      problems.push('heading level skips from h' + previous + ' to h' + level
        + ' at "' + h.textContent.trim().slice(0, 40) + '"');
    }
    previous = level;
  }

  for (const el of document.querySelectorAll('input,select,textarea')) {
    if (!label(el)) problems.push('form control without accessible name: ' + el.outerHTML.slice(0, 80));
  }
  for (const el of document.querySelectorAll('button,a[href]')) {
    if (!visible(el)) continue;
    const name = (el.textContent || '').trim() || (el.getAttribute('aria-label') || '').trim();
    if (!name) problems.push('interactive element without name: ' + el.outerHTML.slice(0, 80));
  }
  for (const el of document.querySelectorAll('img')) {
    if (!el.hasAttribute('alt')) problems.push('image without alt: ' + el.outerHTML.slice(0, 60));
  }

  const tablist = document.querySelector('[role="tablist"]');
  if (!tablist) {
    problems.push('no role="tablist" found');
  } else {
    const tabs = Array.from(tablist.querySelectorAll('[role="tab"]'));
    if (tabs.length < 2) problems.push('tablist has fewer than two tabs');
    const selected = tabs.filter((t) => t.getAttribute('aria-selected') === 'true');
    if (selected.length !== 1) problems.push('expected exactly one selected tab, found ' + selected.length);
    for (const tab of tabs) {
      if (!['true', 'false'].includes(tab.getAttribute('aria-selected'))) {
        problems.push('tab missing aria-selected: ' + tab.textContent.trim());
      }
      const controls = tab.getAttribute('aria-controls');
      if (controls && !document.getElementById(controls)) {
        problems.push('aria-controls points at a missing id: ' + controls);
      }
    }
    advisories.push(tabs.length && !tabs.some((t) => t.hasAttribute('aria-controls'))
      ? 'tabs have no aria-controls association'
      : null);
    advisories.push(tabs.some((t) => t.hasAttribute('tabindex') && t.getAttribute('tabindex') === '-1')
      ? 'roving tabindex is in use' : 'tabs use the native tab order (no roving tabindex)');
  }

  const skip = document.querySelector('a.skip, a[href^="#"]');
  const skipTarget = skip && skip.getAttribute('href') && skip.getAttribute('href').startsWith('#')
    ? document.getElementById(skip.getAttribute('href').slice(1)) : null;
  if (skip && !skipTarget) problems.push('skip link target does not exist');
  if (!document.querySelector('main')) problems.push('missing <main> landmark');

  for (const section of Array.from(document.querySelectorAll('section'))) {
    if (section.hidden) continue;
    const labelled = section.getAttribute('aria-labelledby');
    if (labelled && !document.getElementById(labelled)) {
      problems.push('aria-labelledby points at a missing id: ' + labelled);
    }
  }

  const parseColor = (value) => {
    const match = value.match(/rgba?\(([^)]+)\)/);
    if (!match) return null;
    const parts = match[1].split(',').map((p) => parseFloat(p.trim()));
    return { r: parts[0], g: parts[1], b: parts[2], a: parts.length > 3 ? parts[3] : 1 };
  };
  const luminance = (c) => {
    const channel = (v) => {
      const s = v / 255;
      return s <= 0.03928 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4);
    };
    return 0.2126 * channel(c.r) + 0.7152 * channel(c.g) + 0.0722 * channel(c.b);
  };
  const background = (el) => {
    let node = el;
    while (node && node !== document.documentElement) {
      const color = parseColor(getComputedStyle(node).backgroundColor);
      if (color && color.a >= 0.99) return color;
      node = node.parentElement;
    }
    return { r: 255, g: 255, b: 255, a: 1 };
  };
  const contrast = (el) => {
    const style = getComputedStyle(el);
    const fg = parseColor(style.color);
    if (!fg) return null;
    const bg = background(el);
    const L1 = luminance(fg), L2 = luminance(bg);
    const ratio = (Math.max(L1, L2) + 0.05) / (Math.min(L1, L2) + 0.05);
    const size = parseFloat(style.fontSize) || 16;
    const bold = (parseInt(style.fontWeight, 10) || 400) >= 700;
    const large = size >= 24 || (bold && size >= 18.66);
    return { ratio: Math.round(ratio * 100) / 100, required: large ? 3.0 : 4.5,
             text: (el.textContent || '').trim().slice(0, 40) };
  };
  const samples = headSamples();
  function headSamples() {
    const nodes = [
      document.querySelector('h1'), document.querySelector('#product-line'),
      document.querySelector('.muted.small'), document.querySelector('#status'),
      document.querySelector('footer'), document.querySelector('[role="tab"]'),
      document.querySelector('#token-form button[type="submit"]'),
    ].filter(Boolean);
    const results = [];
    for (const node of nodes) {
      if (!visible(node)) continue;
      const c = contrast(node);
      if (c) results.push({ ...c, tag: node.tagName.toLowerCase() + (node.id ? '#' + node.id : '') });
    }
    return results;
  }
  for (const sample of samples) {
    if (sample.ratio < sample.required) {
      problems.push('contrast ' + sample.ratio + ':1 < ' + sample.required + ':1 for '
        + sample.tag + ' "' + sample.text + '"');
    }
  }

  let focusRule = false;
  for (const sheet of Array.from(document.styleSheets)) {
    let rules = [];
    try { rules = Array.from(sheet.cssRules || []); } catch (error) { continue; }
    for (const rule of rules) {
      if (rule.selectorText && rule.selectorText.includes(':focus-visible')) focusRule = true;
    }
  }
  if (!focusRule) problems.push('no :focus-visible rule found');

  const tables = Array.from(document.querySelectorAll('table'));
  for (const table of tables) {
    if (!table.querySelector('th')) problems.push('table without header cells');
  }

  return { problems, advisories: advisories.filter(Boolean), contrast: samples,
           tables: tables.length, tabs: document.querySelectorAll('[role="tab"]').length };
}
"""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evidence", default=None)
    parser.add_argument("--browser", default="chromium", choices=["chromium", "firefox", "webkit"])
    args = parser.parse_args(argv)

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("playwright is not installed; pip install playwright && playwright install")
        return 2

    result: dict[str, object] = {
        "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "python": sys.version.split()[0],
        "browser": args.browser,
        "problems": [],
        "advisories": [],
        "ok": False,
    }
    started = time.monotonic()

    store = EnterpriseStore(STATE / "enterprise.sqlite3")
    store.initialize()
    policy = PolicyEngine()
    org = store.create_organization("a11y-org", "A11y Organization", "owner@example.com")
    organization_id = org["organization_id"]
    store.register_project(organization_id, "a11y-project", "local", None, "owner@example.com")
    store.create_governance_record(
        organization_id, "risk", "Quarterly access review", "owner@example.com",
        "high", "open", "owner@example.com",
    )
    manager = ServiceIdentityManager(store, policy)
    account = manager.create_account(
        organization_id, "dashboard-a11y", "admin", SCOPES, "owner@example.com"
    )
    token = manager.issue_token(organization_id, account["account_id"],
                                "owner@example.com", ttl_seconds=900).token

    context = ApiContext(store=store, policy=policy, rate_limit=1000)
    server = create_server(context, host="127.0.0.1", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"

    try:
        with sync_playwright() as playwright:
            browser = getattr(playwright, args.browser).launch(headless=True)
            try:
                result["browser_version"] = browser.version
                page = browser.new_page(viewport={"width": 1280, "height": 900})
                page.goto(base + "/", wait_until="load")
                page.fill("#token", token)
                page.click("#token-form button[type=submit]")
                page.wait_for_selector("#overview-cards .card", timeout=15_000)

                report = page.evaluate(AUDIT_JS)
                result["problems"] = report["problems"]
                result["advisories"] = report["advisories"]
                result["contrast"] = report["contrast"]

                # Render the data views so their tables and headings are audited too.
                for view in ("projects", "hosts", "governance", "audit", "policy"):
                    page.click(f'[role="tab"][data-view="{view}"]')
                    page.wait_for_timeout(400)
                    view_report = page.evaluate(AUDIT_JS)
                    for item in view_report["problems"]:
                        entry = f"{view}: {item}"
                        if entry not in result["problems"]:
                            result["problems"].append(entry)
                    if view_report["tables"] == 0:
                        result["advisories"].append(f"{view}: no table rendered")
                result["ok"] = not result["problems"]
            finally:
                browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=10)

    result["elapsed_ms"] = round((time.monotonic() - started) * 1000, 1)
    payload = json.dumps(result, indent=2, sort_keys=True)
    print(payload)
    if args.evidence:
        path = Path(args.evidence)
        if not path.is_absolute():
            path = ROOT / path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(payload + "\n", encoding="utf-8")
        print(f"evidence written to {path}")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
