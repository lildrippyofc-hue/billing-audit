/* Tully NY My Portal -- BETA (menu entry + tab).
 *
 * This file is NOT part of index.html. The server hands it out only to the "james" login (GET /api/tully/beta/ui.js answers
 * 404 to everyone else) and index.html only asks for it when /api/me or /api/login says tully_beta. It adds one menu entry and
 * one tab panel after the Minnesota ones, and removes them again on sign-out.
 *
 * The portal itself is /tully/beta/ (also james-only): the Minnesota My Portal, built on request by the server and pointed at
 * Tully's DMS and Tully's own notes/chat/unloader data. This tab just shows it in a frame. It uses these globals from
 * index.html: selectTab, closeSectionMenu, applyRoleAccess.
 */
(function () {
  "use strict";
  if (window.tullyBeta) { window.tullyBeta.mount(); return; }

  var TAB = "myPortalTully";
  var PAGE = "/tully/beta/";
  var mounted = false, btn = null, panel = null, styleEl = null, frame = null;

  var CSS = [
    "#myPortalTullyPanel .tl-banner{background:#fff4d6;border:2px solid #d69e2e;color:#744210;border-radius:10px;padding:8px 14px;margin:0 0 10px;font-weight:600;display:flex;gap:10px;align-items:center;flex-wrap:wrap;}",
    "#myPortalTullyPanel .tl-banner b{background:#d69e2e;color:#fff;border-radius:6px;padding:1px 8px;letter-spacing:.06em;}",
    "#myPortalTullyPanel .tl-banner a{margin-left:auto;font-weight:700;color:inherit;}",
    "#myPortalTullyPanel iframe{width:100%;height:calc(100vh - 190px);min-height:560px;border:1px solid #cbd5e0;border-radius:10px;background:transparent;}",
    ":root.dark #myPortalTullyPanel .tl-banner{background:#3a3012;color:#f6e05e;}"
  ].join("\n");

  var HTML = [
    '<div class="tl-banner"><b>BETA</b><span>Tully NY portal is in testing. Only the james login can see it. Nothing here writes to DMS.</span>',
    '<a href="' + PAGE + '" target="_blank" rel="noopener">Open in its own window &#8599;</a></div>',
    '<div id="tlFrameHost"></div>'
  ].join("");

  function ensureFrame() {
    if (frame || !panel) return;
    frame = document.createElement("iframe");
    frame.title = "Tully NY My Portal (BETA)";
    frame.src = PAGE;
    panel.querySelector("#tlFrameHost").appendChild(frame);
  }
  function onTab(e) { if (e && e.detail === TAB) ensureFrame(); }

  function mount() {
    if (mounted) return;
    var anchorBtn = document.querySelector('.tab-button[data-tab="myPortalMn"]');
    var anchorPanel = document.getElementById("myPortalMnPanel");
    if (!anchorBtn || !anchorPanel) return;
    styleEl = document.createElement("style");
    styleEl.id = "myPortalTullyStyle";
    styleEl.textContent = CSS;
    document.head.appendChild(styleEl);

    btn = document.createElement("button");
    btn.className = "tab-button";
    btn.type = "button";
    btn.setAttribute("aria-selected", "false");
    btn.dataset.tab = TAB;
    btn.dataset.menuLabel = "Live: My Portal (Tully NY) BETA";
    btn.textContent = "My Portal (Tully NY) · BETA";
    btn.addEventListener("click", function () { selectTab(TAB); closeSectionMenu(); });
    anchorBtn.insertAdjacentElement("afterend", btn);

    panel = document.createElement("section");
    panel.id = "myPortalTullyPanel";
    panel.className = "tab-panel";
    panel.setAttribute("aria-label", "Tully NY My Portal (BETA)");
    panel.innerHTML = HTML;
    anchorPanel.insertAdjacentElement("afterend", panel);

    mounted = true;
    document.addEventListener("tabSelected", onTab);
    if (typeof applyRoleAccess === "function") applyRoleAccess();
  }

  function unmount() {
    document.removeEventListener("tabSelected", onTab);
    if (frame) { frame.src = "about:blank"; }          // stop the framed portal polling once signed out
    [btn, panel, styleEl].forEach(function (el) { if (el && el.parentNode) el.parentNode.removeChild(el); });
    btn = panel = styleEl = frame = null;
    mounted = false;
  }

  window.tullyBeta = { mount: mount, unmount: unmount };
  mount();
})();
