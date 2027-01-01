// Remote Access & Desktop Settings modal controller (Tailscale Serve guide, opt-in LAN 0.0.0.0 toggle, ffmpeg status).
import { apiGet, apiPost } from './shared/api.js';
import { escHtml } from './shared/utils.js';

export const LAN_SECURITY_WARNING =
  'Warning: BamBuild has no login password. Enabling LAN access lets any device on your Wi-Fi/network view cameras, browse and slice files in your loaded/allowed project folders, and control connected printers. Never enable this on public or shared networks — use Tailscale instead.';

export function formatBindBadge(net) {
  const host = String(net?.bind_host || '127.0.0.1');
  const port = Number(net?.port || 8012);
  if (host === '0.0.0.0') {
    return { kind: 'lan', label: `LAN Exposed (0.0.0.0:${port})` };
  }
  return { kind: 'local', label: `Local Only (127.0.0.1:${port})` };
}

export async function waitForServerBack(
  targetHost,
  prevPid = null,
  { fetchFn = (...args) => fetch(...args), onReady = null, pollIntervalMs = 450, timeoutMs = 25000 } = {},
) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    const remainingBeforeSleep = deadline - Date.now();
    if (remainingBeforeSleep <= 0) break;
    await new Promise((r) => setTimeout(r, Math.min(pollIntervalMs, remainingBeforeSleep)));
    if (Date.now() >= deadline) break;
    const remaining = deadline - Date.now();
    if (remaining <= 0) break;
    const ctrl = typeof AbortController === 'function' ? new AbortController() : null;
    const reqTimeoutMs = Math.min(4000, remaining);
    const timer = ctrl ? setTimeout(() => ctrl.abort(), reqTimeoutMs) : null;
    try {
      const opts = ctrl ? { cache: 'no-store', signal: ctrl.signal } : { cache: 'no-store' };
      const res = await fetchFn('/health', opts);
      if (!res || !res.ok) continue;
      const data = await res.json();
      if (Date.now() > deadline) break;
      if (!data || data.ok === false) continue;
      const hostMatches = !targetHost || data.bind_host === targetHost;
      const pidChanged = !prevPid || (data.pid != null && data.pid !== prevPid);
      if (hostMatches && pidChanged) {
        if (onReady) await onReady(data);
        return true;
      }
    } catch (_) {} finally {
      if (timer !== null) clearTimeout(timer);
    }
  }
  return false;
}

export function createRemoteAccessUI({ $, toast }) {
  let isOpen = false;
  let netState = null;
  let capState = null;
  let ackChecked = false;
  let busy = false;
  let ffmpegBusy = false;
  let firewallBusy = false;
  let statusNotice = null; // { kind: 'info'|'warn'|'err', text: string }

  async function copyText(text, label = 'Copied') {
    try {
      if (navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(text);
        toast?.(`${label}: ${text}`, 2200);
        return true;
      }
    } catch (_) {}
    toast?.(text, 3000);
    return false;
  }

  function updateTopbarBadge() {
    const btn = $('btn-remote-access');
    if (!btn || !netState) return;
    const isLan = netState.bind_host === '0.0.0.0';
    btn.classList.toggle('lan-exposed', isLan);
    btn.title = isLan
      ? `Remote Access — LAN Exposed (0.0.0.0:${netState.port || 8012})`
      : `Remote Access — Local Only (127.0.0.1:${netState.port || 8012})`;
  }

  async function refresh() {
    try {
      const [net, cap] = await Promise.all([
        apiGet('/api/desktop/network'),
        apiGet('/api/desktop/capabilities'),
      ]);
      netState = net;
      capState = cap;
      if (net?.lan_warning_acknowledged) ackChecked = true;
      updateTopbarBadge();
      if (isOpen) render();
    } catch (e) {
      if (isOpen) {
        statusNotice = { kind: 'err', text: `Could not load Remote Access settings: ${e.message}` };
        render();
      }
    }
  }

  async function captureCurrentHealthPid() {
    try {
      const res = await fetch('/health', { cache: 'no-store' });
      if (!res || !res.ok) return null;
      const data = await res.json();
      return data?.pid ?? null;
    } catch (_) {
      return null;
    }
  }

  async function applyBindHost(targetHost) {
    if (busy || !netState) return;
    const wantsLan = targetHost === '0.0.0.0';
    if (wantsLan && !ackChecked) {
      statusNotice = { kind: 'warn', text: 'Please check the security acknowledgement box before enabling LAN access.' };
      render();
      return;
    }
    busy = true;
    statusNotice = null;
    render();
    try {
      const prevPid = await captureCurrentHealthPid();
      const res = await apiPost('/api/desktop/network', {
        bind_host: targetHost,
        lan_warning_acknowledged: wantsLan ? true : Boolean(netState.lan_warning_acknowledged),
      });
      if (res.restarting) {
        statusNotice = { kind: 'info', text: 'Restarting BamBuild server on the new address…' };
        render();
        const ok = await waitForServerBack(targetHost, prevPid, { onReady: refresh });
        statusNotice = ok
          ? { kind: 'info', text: `Now listening on ${targetHost}:${netState?.port || 8012}.` }
          : { kind: 'warn', text: 'Server is restarting — refresh if the page does not reconnect automatically.' };
      } else if (res.managed_externally) {
        await refresh();
        statusNotice = res.restart_required
          ? {
              kind: 'warn',
              text: 'Setting saved. Your server is managed externally (for example, macOS launchd) — restart the service for the new bind address to take effect.',
            }
          : { kind: 'info', text: 'Network setting saved.' };
      } else {
        await refresh();
      }
    } catch (e) {
      statusNotice = { kind: 'err', text: e.message || 'Failed to update network setting' };
    } finally {
      busy = false;
      render();
    }
  }

  async function runWindowsFirewall() {
    if (firewallBusy) return;
    firewallBusy = true;
    statusNotice = { kind: 'info', text: 'Opening Windows Administrator prompt to allow BamBuild on Private networks…' };
    render();
    try {
      const res = await apiPost('/api/desktop/firewall', {});
      statusNotice = {
        kind: 'info',
        text: res.message || 'Windows Defender Firewall rule added for Private networks.',
      };
      toast?.('Windows Firewall rule added for BamBuild', 3000);
    } catch (e) {
      statusNotice = { kind: 'err', text: e.message || 'Failed to add Windows Firewall rule' };
    } finally {
      firewallBusy = false;
      render();
    }
  }

  async function runInstallFfmpeg() {
    if (ffmpegBusy) return;
    ffmpegBusy = true;
    statusNotice = { kind: 'info', text: 'Installing ffmpeg… this may take a minute.' };
    render();
    try {
      const res = await apiPost('/api/desktop/install-ffmpeg', {});
      await refresh();
      if (res.ffmpeg_installed) {
        statusNotice = { kind: 'info', text: `ffmpeg installed at ${res.ffmpeg_path}.` };
        toast?.('ffmpeg installed — camera streaming & recording are ready', 3200);
        if (typeof window !== 'undefined' && typeof CustomEvent === 'function') {
          window.dispatchEvent(new CustomEvent('bambuild:capabilities-changed', {
            detail: { capabilities: capState },
          }));
        }
      } else {
        statusNotice = { kind: 'err', text: res.error || res.output || 'ffmpeg binary was not found after install' };
      }
    } catch (e) {
      statusNotice = { kind: 'err', text: e.message || 'Failed to install ffmpeg' };
    } finally {
      ffmpegBusy = false;
      render();
    }
  }

  function render() {
    const body = $('remote-access-body');
    if (!body) return;
    if (!netState || !capState) {
      body.innerHTML = `<div class="ra-loading muted">Loading Remote Access &amp; Desktop settings…</div>`;
      return;
    }
    const badge = formatBindBadge(netState);
    const isLan = netState.bind_host === '0.0.0.0';
    const configuredLan = netState.configured_bind_host === '0.0.0.0';
    const canEdit = Boolean(netState.can_edit);
    const activeJob = Boolean(netState.active_print_job);
    const tsCmd = netState.tailscale_cmd || `tailscale serve --bg ${netState.port || 8012}`;
    const lanUrls = Array.isArray(netState.lan_urls) ? netState.lan_urls : [];

    body.innerHTML = `
      <div class="ra-top-row">
        <span class="ra-badge ${badge.kind}">${escHtml(badge.label)}</span>
        <span class="ra-managed muted">${netState.managed_by === 'tauri' ? 'Desktop app managed' : 'Externally managed'}</span>
      </div>

      ${statusNotice ? `<div class="ra-notice ${escHtml(statusNotice.kind)}">${escHtml(statusNotice.text)}</div>` : ''}
      ${netState.restart_required && !statusNotice ? `
        <div class="ra-notice warn">
          Configured for <strong>${escHtml(netState.configured_bind_host)}:${escHtml(String(netState.port || 8012))}</strong>,
          currently listening on <strong>${escHtml(netState.bind_host)}:${escHtml(String(netState.port || 8012))}</strong> until the external service restarts.
        </div>
      ` : ''}

      <section class="ra-card ra-card-ts">
        <div class="ra-card-head">
          <strong>Recommended: Private Remote Access via Tailscale</strong>
          <span class="ra-pill-rec">Recommended</span>
        </div>
        <p class="ra-desc">
          Keep BamBuild bound to <code>127.0.0.1</code> (off your Wi-Fi and off the internet) and expose it privately to your phone and other devices with automatic HTTPS + Tailscale login:
        </p>
        <div class="ra-cmd-row">
          <code class="mono">${escHtml(tsCmd)}</code>
          <button type="button" class="mini" id="ra-copy-ts">Copy</button>
        </div>
      </section>

      <section class="ra-card">
        <div class="ra-card-head">
          <strong>Opt-in Local Network (LAN) Access</strong>
          <span class="muted">${configuredLan ? '0.0.0.0' : '127.0.0.1'}</span>
        </div>
        <div class="ra-warn-box">${escHtml(LAN_SECURITY_WARNING)}</div>
        ${!canEdit ? `
          <div class="ra-readonly-note">
            Network exposure settings can only be changed directly on the host computer (<code>http://127.0.0.1:${escHtml(String(netState.port || 8012))}</code>).
          </div>
        ` : `
          ${activeJob ? `<div class="ra-notice warn">A print job is currently active — wait for it to finish before restarting the server on a new bind address.</div>` : ''}
          ${!configuredLan ? `
            <label class="ra-ack-row">
              <input type="checkbox" id="ra-lan-ack" ${ackChecked ? 'checked' : ''} ${busy ? 'disabled' : ''} />
              <span>I understand — only enable LAN access on a trusted private home network</span>
            </label>
            <div class="ra-actions">
              <button type="button" class="mini ra-btn-warn" id="ra-enable-lan" ${(busy || activeJob || !ackChecked) ? 'disabled' : ''}>
                ${busy ? 'Applying…' : `Enable LAN Access (0.0.0.0:${escHtml(String(netState.port || 8012))})`}
              </button>
            </div>
          ` : `
            <div class="ra-actions">
              <button type="button" class="mini active-btn" id="ra-disable-lan" ${(busy || activeJob) ? 'disabled' : ''}>
                ${busy ? 'Applying…' : 'Switch Back to Local Only (127.0.0.1)'}
              </button>
              ${capState.os === 'windows' ? `
                <button type="button" class="mini" id="ra-win-firewall" ${firewallBusy ? 'disabled' : ''}>
                  ${firewallBusy ? 'Adding Firewall Rule…' : 'Allow in Windows Firewall'}
                </button>
              ` : ''}
            </div>
          `}
        `}
        ${(isLan || configuredLan) && lanUrls.length ? `
          <div class="ra-urls">
            <div class="ra-sub-lbl">Detected LAN URLs</div>
            ${lanUrls.map((u, idx) => `
              <div class="ra-cmd-row">
                <code class="mono">${escHtml(u)}</code>
                <button type="button" class="mini" data-ra-copy-url="${idx}">Copy</button>
              </div>
            `).join('')}
          </div>
        ` : ''}
      </section>

      <section class="ra-card">
        <div class="ra-card-head">
          <strong>Camera Streaming &amp; Video (ffmpeg)</strong>
          <span class="ra-pill ${capState.ffmpeg_installed ? 'ok' : 'warn'}">${capState.ffmpeg_installed ? 'Installed' : 'Not Installed'}</span>
        </div>
        ${capState.ffmpeg_installed ? `
          <p class="ra-desc">RTSPS camera live view and print video recording are ready.<br/><code class="mono ra-path">${escHtml(capState.ffmpeg_path || '')}</code></p>
        ` : `
          <p class="ra-desc"><code>ffmpeg</code> is required for live RTSPS camera streaming and print recording.</p>
          ${capState.can_install_ffmpeg ? `
            <div class="ra-actions">
              <button type="button" class="mini active-btn" id="ra-install-ffmpeg" ${ffmpegBusy ? 'disabled' : ''}>
                ${ffmpegBusy ? 'Installing ffmpeg…' : `Install ffmpeg via ${escHtml(capState.install_method)}`}
              </button>
            </div>
          ` : `
            <div class="ra-cmd-row">
              <code class="mono">${escHtml(capState.manual_hint || 'Install ffmpeg and restart BamBuild')}</code>
              <button type="button" class="mini" id="ra-copy-ff">Copy</button>
            </div>
          `}
        `}
      </section>
    `;

    body.querySelector('#ra-copy-ts')?.addEventListener('click', () => copyText(tsCmd, 'Copied Tailscale command'));
    body.querySelector('#ra-copy-ff')?.addEventListener('click', () => copyText(capState.manual_hint || '', 'Copied install command'));
    body.querySelectorAll('[data-ra-copy-url]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const u = lanUrls[Number(btn.dataset.raCopyUrl)];
        if (u) copyText(u, 'Copied LAN URL');
      });
    });
    body.querySelector('#ra-lan-ack')?.addEventListener('change', (ev) => {
      ackChecked = Boolean(ev.target.checked);
      const enBtn = body.querySelector('#ra-enable-lan');
      if (enBtn) enBtn.disabled = Boolean(busy || activeJob || !ackChecked);
    });
    body.querySelector('#ra-enable-lan')?.addEventListener('click', () => applyBindHost('0.0.0.0'));
    body.querySelector('#ra-disable-lan')?.addEventListener('click', () => applyBindHost('127.0.0.1'));
    body.querySelector('#ra-win-firewall')?.addEventListener('click', () => runWindowsFirewall());
    body.querySelector('#ra-install-ffmpeg')?.addEventListener('click', () => runInstallFfmpeg());
  }

  function open() {
    isOpen = true;
    statusNotice = null;
    $('remote-access-scrim')?.classList.remove('hidden');
    $('remote-access-modal')?.classList.remove('hidden');
    render();
    refresh();
  }

  function close() {
    isOpen = false;
    $('remote-access-scrim')?.classList.add('hidden');
    $('remote-access-modal')?.classList.add('hidden');
    // Clear #remote-access (and ?open=remote-access) so subsequent tray clicks trigger hashchange/open cleanly
    try {
      if (typeof window !== 'undefined' && window.history?.replaceState && window.location) {
        const hashMatches = window.location.hash === '#remote-access';
        const params = new URLSearchParams(window.location.search || '');
        const hasOpenParam = params.get('open') === 'remote-access';
        if (hashMatches || hasOpenParam) {
          if (hasOpenParam) params.delete('open');
          const qs = params.toString();
          const cleanUrl = `${window.location.pathname || '/'}${qs ? `?${qs}` : ''}`;
          window.history.replaceState(null, '', cleanUrl);
        }
      }
    } catch (_) {}
  }

  function init() {
    $('btn-remote-access')?.addEventListener('click', open);
    $('ra-modal-close')?.addEventListener('click', close);
    $('remote-access-scrim')?.addEventListener('click', close);
    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape' && isOpen) close();
    });
    refresh();
    // Support deep link from Tauri tray menu (`?open=remote-access` or `#remote-access`)
    const params = new URLSearchParams(window.location.search || '');
    if (params.get('open') === 'remote-access' || window.location.hash === '#remote-access') {
      open();
    }
    window.addEventListener('hashchange', () => {
      if (window.location.hash === '#remote-access') open();
    });
  }

  function isRemote() {
    if (netState) return !netState.can_edit;
    if (capState && typeof capState.is_remote === 'boolean') return capState.is_remote;
    return null;
  }

  return { init, open, close, refresh, isOpen: () => isOpen, isRemote };
}
