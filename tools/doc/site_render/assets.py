"""Static assets for the Kovar documentation site renderer."""

from __future__ import annotations


STYLE_CSS = """:root {
  --bg: #f6f4ee;
  --surface: #fffdf8;
  --surface-strong: #ebe6dc;
  --ink: #1c2528;
  --muted: #667277;
  --line: #d8d0c3;
  --accent: #0f766e;
  --accent-soft: #d9f0eb;
  --code-bg: #102a2f;
  --code-ink: #d9f3ec;
  --warn: #9a3412;
  --warn-soft: #ffedd5;
  --radius: 12px;
  --shadow: 0 8px 28px rgba(28, 37, 40, .08);
}

* {
  box-sizing: border-box;
}

html {
  scroll-behavior: smooth;
}

body {
  margin: 0;
  background: var(--bg);
  color: var(--ink);
  font: 15px/1.65 ui-serif, Georgia, "Times New Roman", serif;
}

code, pre, input, .identifier, .kind, .eyebrow, .nav-title {
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
}

a {
  color: var(--accent);
}

.skip-link {
  position: absolute;
  left: -9999px;
  top: 0;
  padding: 8px 12px;
  background: var(--surface);
}

.skip-link:focus {
  left: 8px;
  z-index: 10;
}

.layout {
  display: grid;
  grid-template-columns: 270px minmax(0, 1fr);
  min-height: 100vh;
}

.sidebar {
  position: sticky;
  top: 0;
  align-self: start;
  height: 100vh;
  overflow: auto;
  padding: 24px 18px;
  border-right: 1px solid var(--line);
  background: var(--surface-strong);
}

.brand {
  display: block;
  margin-bottom: 18px;
  color: var(--ink);
  font-size: 20px;
  font-weight: 700;
  text-decoration: none;
}

.search label {
  display: block;
  margin-bottom: 6px;
  color: var(--muted);
  font-size: 12px;
}

.search input {
  width: 100%;
  padding: 9px 11px;
  border: 1px solid var(--line);
  border-radius: 9px;
  outline: none;
  background: var(--surface);
  color: var(--ink);
}

.search input:focus {
  border-color: var(--accent);
  box-shadow: 0 0 0 3px var(--accent-soft);
}

.search-results {
  margin-top: 9px;
  overflow: hidden;
  border: 1px solid var(--line);
  border-radius: 10px;
  background: var(--surface);
  box-shadow: var(--shadow);
}

.search-results a {
  display: block;
  padding: 9px 11px;
  border-bottom: 1px solid var(--line);
  color: inherit;
  text-decoration: none;
}

.search-results a:last-child {
  border-bottom: 0;
}

.search-results a:hover,
.search-results a:focus {
  background: var(--accent-soft);
}

.search-hit-kind,
.search-empty {
  color: var(--muted);
  font-size: 11px;
}

.search-hit-kind {
  margin-left: 6px;
}

.search-hit-text {
  overflow: hidden;
  color: var(--muted);
  font-size: 12px;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.site-nav {
  margin-top: 26px;
}

.nav-title {
  margin: 0 0 8px;
  color: var(--muted);
  font-size: 11px;
  letter-spacing: .09em;
  text-transform: uppercase;
}

.site-nav ul {
  margin: 0;
  padding: 0;
  list-style: none;
}

.site-nav > ul > li {
  margin-bottom: 8px;
}

.site-nav a {
  display: block;
  padding: 5px 8px;
  border-radius: 7px;
  color: var(--muted);
  text-decoration: none;
}

.site-nav a:hover {
  background: var(--surface);
  color: var(--ink);
}

.site-nav a.current {
  background: var(--surface);
  color: var(--accent);
  font-weight: 700;
}

.site-nav .module-nav {
  margin-left: 13px;
  border-left: 1px solid var(--line);
  padding-left: 5px;
}

.site-nav .module-nav a {
  padding-top: 3px;
  padding-bottom: 3px;
  font-size: 13px;
}

main {
  width: 100%;
  max-width: 1120px;
  padding: 44px clamp(22px, 5vw, 76px) 92px;
}

h1, h2, h3, h4 {
  line-height: 1.2;
  font-family: ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
}

h1 {
  margin: 0 0 10px;
  font-size: clamp(34px, 5vw, 54px);
  letter-spacing: -.03em;
}

h2 {
  margin: 0 0 16px;
  font-size: 28px;
}

h3 {
  margin: 0 0 10px;
  font-size: 20px;
}

h4 {
  margin: 24px 0 8px;
  color: var(--muted);
  font-size: 12px;
  letter-spacing: .08em;
  text-transform: uppercase;
}

.eyebrow {
  margin: 0 0 8px;
  color: var(--accent);
  font-size: 11px;
  letter-spacing: .14em;
  text-transform: uppercase;
}

.breadcrumb {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin-bottom: 28px;
  color: var(--muted);
  font-size: 13px;
}

.breadcrumb a {
  color: var(--accent);
  text-decoration: none;
}

.header {
  margin-bottom: 34px;
  padding-bottom: 26px;
  border-bottom: 1px solid var(--line);
}

.identifier {
  margin: -2px 0 14px;
  color: var(--muted);
  font-size: 13px;
}

.lead {
  max-width: 76ch;
  font-size: 17px;
}

.doc {
  max-width: 76ch;
  margin: 0 0 14px;
  white-space: pre-wrap;
}

.muted {
  color: var(--muted);
}

.card-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(280px, 1fr));
  gap: 16px;
  margin-top: 24px;
}

.card {
  padding: 19px;
  border: 1px solid var(--line);
  border-radius: var(--radius);
  background: var(--surface);
  box-shadow: var(--shadow);
}

a.card {
  display: block;
  color: inherit;
  text-decoration: none;
}

a.card:hover,
a.card:focus {
  border-color: var(--accent);
}

.card-head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 10px;
}

.card-title {
  font-family: ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
  font-size: 19px;
  font-weight: 700;
}

.module-list {
  margin: 14px 0 0;
  padding: 0;
  list-style: none;
}

.module-list li {
  padding: 5px 0;
  border-top: 1px solid var(--line);
}

.links {
  margin: 18px 0;
  padding: 12px 14px;
  border: 1px solid var(--line);
  border-radius: 10px;
  background: var(--surface);
}

.links ul {
  margin: 0;
  padding: 0;
  list-style: none;
}

.links li {
  margin: 5px 0;
}

.doc-link {
  overflow-wrap: anywhere;
}

.doc-link.broken,
.doc-link.unsafe {
  color: var(--warn);
}

.doc-link.broken::before,
.doc-link.unsafe::before {
  content: "unresolved: ";
  font-size: 11px;
  letter-spacing: .04em;
  text-transform: uppercase;
}

.symbol {
  margin-top: 38px;
  padding-top: 8px;
  border-top: 1px solid var(--line);
  scroll-margin-top: 24px;
}

.symbol-head {
  display: flex;
  align-items: baseline;
  flex-wrap: wrap;
  gap: 10px;
}

.symbol-head a {
  color: var(--ink);
  text-decoration: none;
}

.kind {
  display: inline-block;
  padding: 2px 7px;
  border-radius: 999px;
  background: var(--accent-soft);
  color: var(--accent);
  font-size: 10px;
  letter-spacing: .1em;
  text-transform: uppercase;
}

.signature {
  margin: 0 0 14px;
  padding: 14px 16px;
  overflow: auto;
  border-radius: var(--radius);
  background: var(--code-bg);
  color: var(--code-ink);
  box-shadow: var(--shadow);
}

.signature code {
  white-space: pre;
}

.summary {
  font-weight: 700;
}

.aliases {
  color: var(--muted);
  font-size: 13px;
}

.empty {
  padding: 20px;
  border: 1px dashed var(--line);
  border-radius: var(--radius);
  color: var(--muted);
}

@media (max-width: 780px) {
  .layout {
    display: block;
  }

  .sidebar {
    position: static;
    height: auto;
    border-right: 0;
    border-bottom: 1px solid var(--line);
  }

  .site-nav .module-nav {
    display: none;
  }

  main {
    padding: 30px 18px 64px;
  }
}
"""


SEARCH_JS = """(() => {
  "use strict";

  const script = document.currentScript;
  const input = document.getElementById("renderer:search");
  const results = document.getElementById("renderer:search-results");
  if (!input || !results) return;

  const siteRoot = script && script.dataset.siteRoot ? script.dataset.siteRoot : "";
  const indexUrl = script && script.dataset.searchIndex
    ? script.dataset.searchIndex
    : siteRoot + "search-index.json";

  const normalize = (value) => String(value || "").toLocaleLowerCase();
  const safeSearchUrl = (value) => {
    if (typeof value !== "string" || !value) return "";
    if (value !== value.trim()) return "";
    if (/[\\u0000-\\u001f\\u007f\\\\]/.test(value)) return "";
    if (value.startsWith("/")) return "";
    if (/^[a-z][a-z0-9+.-]*:/i.test(value)) return "";
    const path = value.split(/[?#]/, 1)[0];
    if (path.split("/").some((part) => part === "." || part === "..")) {
      return "";
    }
    return value;
  };
  const entryWords = (entry) => [
    entry.name,
    entry.kind,
    entry.package,
    entry.module,
    entry.signature,
    entry.text,
    ...(Array.isArray(entry.aliases) ? entry.aliases : []),
  ].map(normalize);

  let entries = [];
  const loaded = window.KOVAR_SEARCH_INDEX
    ? Promise.resolve(window.KOVAR_SEARCH_INDEX)
    : fetch(indexUrl)
      .then((response) => response.ok ? response.json() : { entries: [] })
      .catch(() => ({ entries: [] }));

  loaded.then((index) => {
    entries = Array.isArray(index)
      ? index
      : Array.isArray(index.entries) ? index.entries : [];
  });

  const clear = () => {
    results.replaceChildren();
    results.hidden = true;
  };

  const score = (entry, words, query) => {
    const name = normalize(entry.name);
    if (name === query) return 100;
    if (name.startsWith(query)) return 80;
    if (name.includes(query)) return 60;
    const other = words.findIndex((word) => word.includes(query));
    return other < 0 ? 0 : 40 - Math.min(other, 30);
  };

  const render = async () => {
    await loaded;
    const query = normalize(input.value.trim());
    if (!query) {
      clear();
      return;
    }
    const matches = entries
      .map((entry) => ({
        entry,
        url: safeSearchUrl(entry.url),
        words: entryWords(entry),
      }))
      .map((item) => ({ ...item, rank: score(item.entry, item.words, query) }))
      .filter((item) => item.url && item.rank > 0)
      .sort((left, right) => {
        if (left.rank !== right.rank) return right.rank - left.rank;
        const leftName = normalize(left.entry.name);
        const rightName = normalize(right.entry.name);
        if (leftName !== rightName) return leftName < rightName ? -1 : 1;
        return left.entry.url < right.entry.url ? -1 : left.entry.url > right.entry.url ? 1 : 0;
      })
      .slice(0, 12);

    results.replaceChildren();
    if (!matches.length) {
      const empty = document.createElement("div");
      empty.className = "search-empty";
      empty.textContent = "No matching symbols";
      results.append(empty);
      results.hidden = false;
      return;
    }

    for (const { entry, url } of matches) {
      const link = document.createElement("a");
      link.href = siteRoot + url;

      const name = document.createElement("span");
      name.textContent = entry.name;
      const kind = document.createElement("span");
      kind.className = "search-hit-kind";
      kind.textContent = [entry.kind, entry.package, entry.module].filter(Boolean).join(" · ");
      link.append(name, kind);

      if (entry.signature || entry.text) {
        const detail = document.createElement("div");
        detail.className = "search-hit-text";
        detail.textContent = entry.signature || String(entry.text || "").replace(/\\s+/g, " ");
        link.append(detail);
      }
      results.append(link);
    }
    results.hidden = false;
  };

  input.addEventListener("input", render);
  input.addEventListener("focus", render);
  document.addEventListener("keydown", (event) => {
    if (event.key === "/" && document.activeElement !== input) {
      event.preventDefault();
      input.focus();
    }
    if (event.key === "Escape") {
      input.value = "";
      clear();
      input.blur();
    }
  });
})();
"""
