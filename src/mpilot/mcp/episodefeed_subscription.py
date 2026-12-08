"""EpisodeFeed subscription through its authenticated user interface."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from typing import Any
from uuid import uuid4


_ORIGIN = "https://episodefeed.com"
_IMDB_ID = re.compile(r"tt[0-9]{7,12}")
_SHOW_ID = re.compile(r"[1-9][0-9]*")
_EDIT_PATH = re.compile(r"/my-shows/[1-9][0-9]*/edit")
_FEED_FINGERPRINT = re.compile(r"[0-9a-f]{64}")
_SUBSCRIPTION_LOCK = threading.Lock()
_PAGE_STATUSES = {
    "feed": {"feed_found"},
    "lookup": {"found", "not_found", "identity_mismatch"},
    "select": {"selected", "not_found", "identity_mismatch"},
    "list": {"existing", "missing"},
    "read_preference": {"subscribed", "preference_conflict"},
    "set_preference": {"preference_set"},
    "save": {"save_clicked"},
}

# Read and act on the public UI using its visible labels and canonical links.
# Emit only the operation's evidence, never page text or account preferences.
_PAGE = r"""
({action, imdb, showId, editPath}) => {
    const result = (status, facts = {}) => ({status, ...facts});
    const text = node => (node?.innerText || '').trim().replace(/\s+/g, ' ');
    const title = node => text(node).replace(/\s+\((?:18|19|20)[0-9]{2}\s*·[^()]+\)$/, '');
    const accessibleName = node => (node.getAttribute('aria-labelledby') || '').split(/\s+/)
        .filter(Boolean).map(id => text(document.getElementById(id))).join(' ').trim()
        || node.getAttribute('aria-label') || [...(node.labels || [])].map(text).join(' ').trim();
    const visible = node => node.getClientRects().length > 0
        && getComputedStyle(node).visibility === 'visible';
    const all = (root, selector) => [...root.querySelectorAll(selector)].filter(visible);
    const path = (node) => {
        const url = new URL(node.href);
        return url.origin === location.origin && !url.search && !url.hash ? url.pathname : '';
    };
    const showPath = `/tv-shows/${showId}`;
    const buttons = (root, name) => all(root, 'button, input[type="submit"], [role="button"]')
        .filter(node => (text(node) || node.value || node.getAttribute('aria-label')) === name);
    const writable = node => !node.matches(':disabled, [aria-disabled="true"]');
    const headings = all(document, 'h1, h2, h3, [role="heading"]');
    const links = all(document, 'a[href]');
    const checkboxes = name => all(document, 'input[type="checkbox"]')
        .filter(input => [...input.labels].some(label => text(label) === name)
            || input.getAttribute('aria-label') === name);

    if (location.origin !== 'https://episodefeed.com') return result('unavailable');
    if (all(document, 'input[type="password"]').length) return result('login_required');

    if (action === 'feed') {
        if (location.pathname !== '/my-feed' || !headings.some(node => text(node) === 'My Feed')) {
            return result('unavailable');
        }
        const regions = all(document, 'section, [role="region"]')
            .filter(section => accessibleName(section) === 'Your feeds');
        if (regions.length !== 1) return result('unavailable');
        const fields = all(regions[0], 'input').filter(input => accessibleName(input) === 'RSS feed');
        if (fields.length !== 1) return result('unavailable');
        const value = fields[0].value;
        let feed;
        try {
            feed = new URL(value);
        } catch {
            return result('unavailable');
        }
        if (value !== value.trim() || feed.origin !== location.origin || feed.username || feed.password
            || !/^\/rss\/.+/.test(feed.pathname) || feed.hash) {
            return result('unavailable');
        }
        return crypto.subtle.digest('SHA-256', new TextEncoder().encode(value)).then(bytes => {
            const fingerprint = [...new Uint8Array(bytes)].map(byte => byte.toString(16).padStart(2, '0')).join('');
            return result('feed_found', {feed_fingerprint: fingerprint});
        });
    }

    if (action === 'lookup' || action === 'select') {
        if (location.pathname !== '/my-shows/add' ||
            new URLSearchParams(location.search).get('imdb') !== imdb) {
            return result('unavailable');
        }
        const matches = links.filter(link => /^\/tv-shows\/[1-9][0-9]*$/.test(path(link)));
        const ids = new Set(matches.map(path));
        if (ids.size === 0) {
            const alerts = all(document, '[role="alert"], [role="status"]');
            return result(alerts.some(node => /^(?:no (?:shows|results)(?: found)?|show not found)\.?$/i.test(text(node)))
                ? 'not_found' : 'unavailable');
        }
        if (ids.size !== 1) return result('identity_mismatch');
        const titled = matches.filter(link => text(link));
        const titles = new Set(titled.map(title));
        if (titles.size !== 1) return result('unavailable');
        const link = titled[0];
        const id = path(link).split('/').pop();
        let select = null;
        for (let group = link.parentElement; group && group !== document.body; group = group.parentElement) {
            const controls = buttons(group, 'Select');
            if (!controls.length) continue;
            if (controls.length === 1 && writable(controls[0])) select = controls[0];
            break;
        }
        if (action === 'lookup') {
            return result('found', {show_id: id, release_title: title(link), selectable: Boolean(select)});
        }
        if (id !== showId) return result('identity_mismatch');
        if (!select) return result('unavailable');
        select.click();
        return result('selected');
    }

    if (action === 'list') {
        if (location.pathname !== '/my-shows' || !headings.some(node => text(node) === 'My Shows')) {
            return result('unavailable');
        }
        const canonical = links.filter(link => path(link) === showPath);
        const rows = new Set(canonical.map(link => link.closest('tr, [role="row"]')));
        if (rows.size === 1 && !rows.has(null)) {
            const row = [...rows][0];
            const edits = all(row, 'a[href]').filter(link =>
                (/^Edit(?: |$)/.test(text(link)) || /^Edit(?: |$)/.test(link.getAttribute('aria-label') || ''))
                && /^\/my-shows\/[1-9][0-9]*\/edit$/.test(path(link)));
            if (edits.length === 1) return result('existing', {edit_path: path(edits[0])});
        }
        if (canonical.length) return result('unavailable');
        const pagination = all(document, '[aria-label*="pagination" i], [rel="next"], [rel="prev"]');
        const pagedLinks = links.some(link => {
            const url = new URL(link.href);
            return url.origin === location.origin && url.pathname === '/my-shows' && url.search;
        });
        if (pagination.length || pagedLinks) return result('unavailable');
        const showRows = all(document, 'tr, [role="row"]').some(row =>
            all(row, 'a[href]').some(link => /^\/tv-shows\/[1-9][0-9]*$/.test(path(link))) &&
            all(row, 'a[href]').some(link => /^\/my-shows\/[1-9][0-9]*\/edit$/.test(path(link))));
        const empty = all(document, 'main p, [role="status"]').some(node =>
            /^(?:no shows|you have(?:n't added| not added| no) (?:any )?shows(?: yet)?)\.?$/i.test(text(node)));
        return result(showRows || empty ? 'missing' : 'unavailable');
    }

    const editing = action === 'read_preference';
    if (editing ? location.pathname !== editPath || !headings.some(node => text(node).startsWith('Edit '))
        : location.pathname !== '/my-shows/add' ||
            new URLSearchParams(location.search).get('imdb') !== imdb ||
            !headings.some(node => text(node) === 'Preferences')) {
        return result('unavailable');
    }
    const newOnly = checkboxes('New episodes only');
    if (newOnly.length !== 1) return result('unavailable');
    const [checkbox] = newOnly;
    const container = checkbox.closest('form') || checkbox.closest('[role="dialog"], dialog');
    if (!container) return result('unavailable');
    const save = buttons(container, 'Save');
    const cancelCount = buttons(container, 'Cancel').length +
        all(container, 'a[href]').filter(link => text(link) === 'Cancel').length;
    if (save.length !== 1 || cancelCount !== 1) return result('unavailable');
    if (editing) {
        return result(writable(checkbox) && checkbox.checked
            ? 'subscribed' : 'preference_conflict');
    }
    if (action === 'set_preference' && !checkbox.checked && writable(checkbox)) checkbox.click();
    if (!writable(checkbox) || !checkbox.checked || !writable(save[0])) {
        return result('unavailable');
    }
    if (action === 'set_preference') return result('preference_set');
    if (action === 'save') {
        // OpenCLI may retry an evaluation interrupted by a navigation. A marker
        // in this fresh tab persists across same-origin document navigations.
        const key = `mpilot-episodefeed-save-${imdb}`;
        if (sessionStorage.getItem(key)) return result('save_clicked');
        sessionStorage.setItem(key, '1');
        save[0].click();
        return result('save_clicked');
    }
    return result('unavailable');
}
"""


class _BrowserError(Exception):
    """The browser command could not provide the required evidence."""


@dataclass(frozen=True)
class EpisodeFeedSubscription:
    profile: str
    executable: str = "opencli"
    session_prefix: str = "mpilot-episodefeed"

    @classmethod
    def from_env(cls) -> EpisodeFeedSubscription | None:
        profile = os.environ.get("MPILOT_EPISODEFEED_OPENCLI_PROFILE", "").strip()
        session_prefix = os.environ.get("MPILOT_EPISODEFEED_OPENCLI_SESSION", "mpilot-episodefeed").strip()
        executable = shutil.which(os.environ.get("MPILOT_EPISODEFEED_OPENCLI_BIN", "opencli"))
        if not profile or not executable or not re.fullmatch(r"[a-zA-Z0-9_-]{1,48}", session_prefix):
            return None
        return cls(profile, executable, session_prefix)

    async def inspect(self, imdb_id: str) -> dict[str, Any]:
        return await asyncio.to_thread(self._run, imdb_id, None, None)

    async def subscribe(self, imdb_id: str, show_id: str, *, feed_fingerprint: str) -> dict[str, Any]:
        if not isinstance(show_id, str) or not _SHOW_ID.fullmatch(show_id):
            return {"status": "identity_mismatch"}
        if not isinstance(feed_fingerprint, str) or not _FEED_FINGERPRINT.fullmatch(feed_fingerprint):
            return {"status": "feed_mismatch"}
        return await asyncio.to_thread(self._run, imdb_id, show_id, feed_fingerprint)

    def _run(self, imdb_id: str, show_id: str | None, expected_feed: str | None) -> dict[str, Any]:
        if not isinstance(imdb_id, str) or not _IMDB_ID.fullmatch(imdb_id):
            return {"status": "identity_mismatch"}
        browser = _Browser(self.executable, self.profile, f"{self.session_prefix}-{uuid4().hex}")
        with _SUBSCRIPTION_LOCK:
            try:
                browser.open_owned_tab()
                result = self._workflow(browser, imdb_id, show_id, expected_feed)
            except _BrowserError:
                result = {"status": "unavailable"}
            finally:
                cleanup_verified = browser.cleanup()
        if not cleanup_verified:
            result["cleanup_verified"] = False
        return result

    @staticmethod
    def _workflow(
        browser: _Browser, imdb_id: str, confirmed_show: str | None, expected_feed: str | None,
    ) -> dict[str, Any]:
        lookup = f"/my-shows/add?imdb={imdb_id}"
        browser.navigate(lookup)
        match = browser.evaluate("lookup", imdb=imdb_id)
        if match["status"] != "found":
            return match
        show_id = match.get("show_id")
        title = match.get("release_title")
        if not isinstance(show_id, str) or not _SHOW_ID.fullmatch(show_id) or not isinstance(title, str) or not title:
            raise _BrowserError()
        if confirmed_show is not None and show_id != confirmed_show:
            return {"status": "identity_mismatch"}
        facts = {"show_id": show_id, "release_title": title}
        state = browser.subscription_state(show_id)
        feed = browser.feed_identity()
        if feed["status"] != "feed_found":
            return {"status": feed["status"]}
        fingerprint = feed["feed_fingerprint"]
        if expected_feed is not None and fingerprint != expected_feed:
            return {"status": "feed_mismatch"}
        verified = {**facts, "feed_fingerprint": fingerprint}
        if state == "subscribed":
            return {"status": state, **verified}
        if state != "missing":
            return {"status": state, **facts}
        if match.get("selectable") is not True:
            return {"status": "unavailable", **facts}
        if confirmed_show is None:
            return {"status": "found", **verified}

        browser.navigate(lookup)
        selection = browser.evaluate("select", imdb=imdb_id, showId=show_id)
        if selection["status"] != "selected":
            return {"status": selection["status"], **facts}
        preference = browser.evaluate("set_preference", imdb=imdb_id)
        if preference["status"] != "preference_set":
            return {"status": preference["status"], **facts}

        try:
            browser.evaluate("save", imdb=imdb_id)
        except _BrowserError:
            # The click may have reached the service despite the lost response.
            pass
        # Give the site's submit request time to settle before leaving the form.
        time.sleep(2)
        try:
            if (browser.subscription_state(show_id) == "subscribed"
                    and browser.feed_identity().get("feed_fingerprint") == fingerprint):
                return {"status": "subscribed", **verified}
        except _BrowserError:
            pass
        return {"status": "save_unverified", **facts}


class _Browser:
    def __init__(self, executable: str, profile: str, session: str):
        self.executable = executable
        self.options = ("--profile", profile, "--session", session, "--window", "background")
        self.target: str | None = None
        self.owned_targets: set[str] = set()
        self.open_attempted = False
        self.deadline = time.monotonic() + 55

    def _command(self, *args: str) -> Any:
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise _BrowserError()
        try:
            execution = subprocess.run(
                [self.executable, "browser", *args, *self.options],
                check=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                timeout=min(remaining, 25),
            )
            response = json.loads(execution.stdout)
        except (OSError, ValueError, subprocess.SubprocessError):
            raise _BrowserError() from None
        if not isinstance(response, dict) or response.get("ok") is not True or "data" not in response:
            raise _BrowserError()
        return response["data"]

    def _targets(self) -> set[str]:
        rows = self._command("tab", "list")
        if not isinstance(rows, list) or not all(
            isinstance(row, dict) and isinstance(row.get("page"), str) and row["page"]
            for row in rows
        ):
            raise _BrowserError()
        return {row["page"] for row in rows}

    def open_owned_tab(self) -> None:
        if self._targets():
            raise _BrowserError()
        self.open_attempted = True
        created = self._command("tab", "new", "about:blank")
        if not isinstance(created, dict) or not isinstance(created.get("page"), str) or not created["page"]:
            raise _BrowserError()
        self.target = created["page"]
        self.owned_targets.add(self.target)

    def navigate(self, path: str) -> None:
        target = self._require_target()
        opened = self._command("open", f"{_ORIGIN}{path}", "--tab", target)
        if not isinstance(opened, dict) or not isinstance(opened.get("page"), str) or not opened["page"]:
            raise _BrowserError()
        if opened["page"] != target:
            # OpenCLI can create a new page if the target detached mid-navigation.
            self.owned_targets.add(opened["page"])
            raise _BrowserError()

    def evaluate(self, action: str, **facts: str) -> dict[str, Any]:
        script = f"({_PAGE})({json.dumps({'action': action, **facts})})"
        result = self._command("eval", script, "--tab", self._require_target())
        if not isinstance(result, dict) or not isinstance(result.get("status"), str):
            raise _BrowserError()
        if result["status"] not in _PAGE_STATUSES[action] | {"unavailable", "login_required"}:
            raise _BrowserError()
        return result

    def _require_target(self) -> str:
        if self.target is None:
            raise _BrowserError()
        return self.target

    def feed_identity(self) -> dict[str, Any]:
        self.navigate("/my-feed")
        result = self.evaluate("feed")
        if result["status"] != "feed_found":
            return {"status": result["status"]}
        fingerprint = result.get("feed_fingerprint")
        if not isinstance(fingerprint, str) or not _FEED_FINGERPRINT.fullmatch(fingerprint):
            raise _BrowserError()
        return {"status": "feed_found", "feed_fingerprint": fingerprint}

    def subscription_state(self, show_id: str) -> str:
        self.navigate("/my-shows")
        entry = self.evaluate("list", showId=show_id)
        if entry["status"] != "existing":
            return entry["status"]
        edit_path = entry.get("edit_path")
        if not isinstance(edit_path, str) or not _EDIT_PATH.fullmatch(edit_path):
            raise _BrowserError()
        self.navigate(edit_path)
        return self.evaluate("read_preference", editPath=edit_path)["status"]

    def cleanup(self) -> bool:
        if not self.open_attempted:
            return True
        self.deadline = time.monotonic() + 15
        try:
            targets = self._targets()
            if not self.owned_targets:
                # The fresh session started empty. A lost create result can leave one target.
                if len(targets) != 1:
                    return not targets
                self.owned_targets = targets
            for target in self.owned_targets & targets:
                self._command("tab", "close", target)
            return not self._targets()
        except _BrowserError:
            return False
