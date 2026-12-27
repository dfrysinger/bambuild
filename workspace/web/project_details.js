// Bambu Studio-style Project Details Modal:
// MakerWorld Title, Designer, License, Cover, Photo Gallery (Model + Profile Pictures),
// sanitized rich HTML Model & Profile Descriptions, Assembly Guides, BOM & Attachments.
import { escHtml as escapeHtml, fmtBytes, fmtDuration, safeCssColor } from './shared/utils.js';

const ALLOWED_TAGS = new Set([
  'P', 'BR', 'HR', 'DIV', 'SPAN',
  'H1', 'H2', 'H3', 'H4', 'H5', 'H6',
  'STRONG', 'B', 'EM', 'I', 'U', 'S', 'DEL', 'SMALL', 'SUB', 'SUP',
  'UL', 'OL', 'LI', 'BLOCKQUOTE', 'PRE', 'CODE',
  'A', 'IMG',
  'TABLE', 'THEAD', 'TBODY', 'TR', 'TH', 'TD',
]);

function isSafeUrl(url, { allowDataImage = false } = {}) {
  const s = String(url || '').trim();
  if (!s) return false;
  if (s.startsWith('/') && !s.startsWith('//')) return true;
  if (/^https?:\/\//i.test(s)) return true;
  if (allowDataImage && /^data:image\/(?:png|jpeg|jpg|webp|gif);base64,/i.test(s)) return true;
  return false;
}

/**
 * Sanitize MakerWorld / Bambu Studio rich HTML descriptions for safe dark-theme rendering.
 * Strips scripts, iframes, event handlers, unsafe URLs, and inline light/dark color overrides.
 */
export function sanitizeRichHtml(rawHtml) {
  const raw = String(rawHtml || '').trim();
  if (!raw) return '';
  if (!/<[a-z][\s\S]*>/i.test(raw)) {
    return raw.split(/\n{2,}/).map((para) => `<p>${escapeHtml(para).replace(/\n/g, '<br>')}</p>`).join('');
  }
  const doc = new DOMParser().parseFromString(raw, 'text/html');
  const walk = (node) => {
    if (node.nodeType === 3) {
      return escapeHtml(node.textContent || '');
    }
    if (node.nodeType !== 1) return '';
    const tag = node.tagName.toUpperCase();
    if (tag === 'SCRIPT' || tag === 'STYLE' || tag === 'IFRAME' || tag === 'OBJECT' || tag === 'EMBED' || tag === 'SVG') {
      return '';
    }
    const inner = [...node.childNodes].map(walk).join('');
    if (!ALLOWED_TAGS.has(tag)) return inner;
    const lc = tag.toLowerCase();
    if (lc === 'br' || lc === 'hr') return `<${lc}>`;
    if (lc === 'a') {
      const href = node.getAttribute('href') || '';
      if (!isSafeUrl(href)) return inner;
      return `<a href="${escapeHtml(href)}" target="_blank" rel="noopener noreferrer">${inner || escapeHtml(href)}</a>`;
    }
    if (lc === 'img') {
      const src = node.getAttribute('src') || '';
      if (!isSafeUrl(src, { allowDataImage: true })) return '';
      const alt = node.getAttribute('alt') || '';
      return `<img src="${escapeHtml(src)}" alt="${escapeHtml(alt)}" loading="lazy" />`;
    }
    return `<${lc}>${inner}</${lc}>`;
  };
  return [...doc.body.childNodes].map(walk).join('').trim();
}

export function createProjectDetailsModal({ $, toast }) {
  let openFlag = false;
  let lightboxUrls = [];
  let lightboxIdx = 0;

  function auxUrl(projectId, relPath, mtime) {
    const qs = new URLSearchParams();
    if (projectId) qs.set('project_id', projectId);
    qs.set('path', relPath);
    if (mtime) qs.set('v', String(mtime));
    return `/api/project/aux?${qs.toString()}`;
  }

  function closeLightbox() {
    $('project-lightbox')?.classList.add('hidden');
    lightboxUrls = [];
  }

  function renderLightbox() {
    const lb = $('project-lightbox');
    if (!lb || !lightboxUrls.length) return;
    const cur = lightboxUrls[lightboxIdx];
    const multi = lightboxUrls.length > 1;
    lb.innerHTML = `
      <div class="proj-lb-bar">
        <span class="proj-lb-title">${escapeHtml(cur.name || '')} ${multi ? `(${lightboxIdx + 1}/${lightboxUrls.length})` : ''}</span>
        <button class="dup-ico-btn" id="proj-lb-close" type="button" aria-label="Close">×</button>
      </div>
      <div class="proj-lb-stage">
        ${multi ? '<button class="proj-lb-nav prev" id="proj-lb-prev" type="button" aria-label="Previous">‹</button>' : ''}
        <img src="${escapeHtml(cur.url)}" alt="${escapeHtml(cur.name || '')}" />
        ${multi ? '<button class="proj-lb-nav next" id="proj-lb-next" type="button" aria-label="Next">›</button>' : ''}
      </div>
    `;
    lb.classList.remove('hidden');
    lb.querySelector('#proj-lb-close').onclick = () => closeLightbox();
    lb.onclick = (e) => { if (e.target === lb || e.target.classList.contains('proj-lb-stage')) closeLightbox(); };
    lb.querySelector('#proj-lb-prev')?.addEventListener('click', (e) => {
      e.stopPropagation();
      lightboxIdx = (lightboxIdx - 1 + lightboxUrls.length) % lightboxUrls.length;
      renderLightbox();
    });
    lb.querySelector('#proj-lb-next')?.addEventListener('click', (e) => {
      e.stopPropagation();
      lightboxIdx = (lightboxIdx + 1) % lightboxUrls.length;
      renderLightbox();
    });
  }

  function close() {
    closeLightbox();
    openFlag = false;
    $('project-details-scrim')?.classList.add('hidden');
    $('project-details-modal')?.classList.add('hidden');
  }

  function renderAttachments(title, list, projectId, mtime) {
    if (!list?.length) return '';
    const rows = list.map((f) => {
      const url = auxUrl(projectId, f.path, mtime);
      const icon = f.kind === 'pdf' ? '📄' : (f.kind === 'image' ? '🖼' : '📎');
      return `
        <a class="proj-att-row" href="${escapeHtml(url)}" target="_blank" rel="noopener noreferrer">
          <span class="proj-att-ico">${icon}</span>
          <span class="proj-att-name">${escapeHtml(f.name)}</span>
          <span class="proj-att-size muted">${escapeHtml(fmtBytes(f.size))}</span>
        </a>
      `;
    }).join('');
    return `
      <section class="proj-det-sec">
        <div class="proj-det-sec-title">${escapeHtml(title)} <span class="badge">${list.length}</span></div>
        <div class="proj-att-list">${rows}</div>
      </section>
    `;
  }

  function renderDetails(d) {
    const body = $('pd-det-body');
    const titleEl = $('pd-det-title');
    if (!body) return;
    const m = d.meta || {};
    const sum = d.summary || {};
    const displayTitle = m.Title || d.project_name || d.file_name || 'Project Details';
    if (titleEl) titleEl.textContent = displayTitle;

    const pid = d.project_id || '';
    const mt = d.mtime || 0;
    const coverSrc = d.cover_path ? auxUrl(pid, d.cover_path, mt) : '';

    const metaChips = [];
    if (m.Designer) metaChips.push(`<span>By <strong>${escapeHtml(m.Designer)}</strong></span>`);
    if (m.License) metaChips.push(`<span>${escapeHtml(m.License)}</span>`);
    if (m.CreationDate) metaChips.push(`<span>${escapeHtml(m.CreationDate)}</span>`);
    if (m.Application) metaChips.push(`<span class="muted">${escapeHtml(m.Application)}</span>`);

    const statPills = [];
    if (sum.plate_count) statPills.push(`<span class="proj-stat-pill">${sum.plate_count} plate${sum.plate_count === 1 ? '' : 's'}</span>`);
    if (sum.part_count) statPills.push(`<span class="proj-stat-pill">${sum.part_count} part${sum.part_count === 1 ? '' : 's'}</span>`);
    if (sum.total_time_s > 0) statPills.push(`<span class="proj-stat-pill">⏱ ${escapeHtml(fmtDuration(sum.total_time_s))}</span>`);
    if (sum.total_weight_g > 0) statPills.push(`<span class="proj-stat-pill">${sum.total_weight_g.toFixed(0)} g</span>`);
    if (sum.printer_model) statPills.push(`<span class="proj-stat-pill">${escapeHtml(sum.printer_model)}${sum.nozzle_mm ? ` · ${escapeHtml(sum.nozzle_mm)}mm` : ''}</span>`);

    const filDots = (sum.filaments || []).map((f) => (
      `<span class="proj-fil-chip"><i style="background:${safeCssColor(f.hex)}"></i>${escapeHtml(f.name || f.material)}</span>`
    )).join('');

    const seenPicNames = new Set();
    const allPics = [];
    for (const p of [...(d.model_pictures || []), ...(d.profile_pictures || [])]) {
      if (!p?.path || seenPicNames.has(p.name)) continue;
      seenPicNames.add(p.name);
      allPics.push({ ...p, url: auxUrl(pid, p.path, mt) });
    }
    const galleryHtml = allPics.length ? `
      <section class="proj-det-sec">
        <div class="proj-det-sec-title">Pictures <span class="badge">${allPics.length}</span></div>
        <div class="proj-det-gallery">
          ${allPics.map((p, idx) => `
            <button class="proj-det-thumb" type="button" data-pic-idx="${idx}" title="${escapeHtml(p.name)}">
              <img src="${escapeHtml(p.url)}" alt="${escapeHtml(p.name)}" loading="lazy" />
            </button>
          `).join('')}
        </div>
      </section>
    ` : '';

    const modelDescHtml = sanitizeRichHtml(m.Description);
    const profDescHtml = sanitizeRichHtml(m.ProfileDescription);

    const descSec = modelDescHtml ? `
      <section class="proj-det-sec">
        <div class="proj-det-sec-title">Model Description</div>
        <div class="proj-det-rich">${modelDescHtml}</div>
      </section>
    ` : '';

    const profSec = (m.ProfileTitle || profDescHtml) ? `
      <section class="proj-det-sec">
        <div class="proj-det-sec-title">Print Profile${m.ProfileTitle ? ` · ${escapeHtml(m.ProfileTitle)}` : ''}</div>
        ${profDescHtml ? `<div class="proj-det-rich">${profDescHtml}</div>` : ''}
      </section>
    ` : '';

    const attHtml = [
      renderAttachments('Assembly Guide', d.assembly_guides, pid, mt),
      renderAttachments('Bill of Materials', d.bom_files, pid, mt),
      renderAttachments('Other Files', d.other_files, pid, mt),
    ].join('');

    const emptyNote = (!d.has_rich_details) ? `
      <div class="proj-det-empty muted">
        No MakerWorld description, pictures, or assembly attachments are embedded in this .3mf file.
      </div>
    ` : '';

    body.innerHTML = `
      <div class="proj-det-hero">
        ${coverSrc ? `<img class="proj-det-cover" src="${escapeHtml(coverSrc)}" alt="" />` : ''}
        <div class="proj-det-hero-info">
          <h3 class="proj-det-h">${escapeHtml(displayTitle)}</h3>
          ${metaChips.length ? `<div class="proj-det-meta">${metaChips.join(' · ')}</div>` : ''}
          ${statPills.length ? `<div class="proj-det-stats">${statPills.join('')}</div>` : ''}
          ${filDots ? `<div class="proj-det-fils">${filDots}</div>` : ''}
        </div>
      </div>
      ${galleryHtml}
      ${descSec}
      ${profSec}
      ${attHtml}
      ${emptyNote}
    `;

    body.querySelectorAll('[data-pic-idx]').forEach((btn) => {
      btn.onclick = () => {
        lightboxUrls = allPics.map((p) => ({ url: p.url, name: p.name }));
        lightboxIdx = Number(btn.dataset.picIdx) || 0;
        renderLightbox();
      };
    });
  }

  async function open(projectId = null) {
    const scrim = $('project-details-scrim');
    const modal = $('project-details-modal');
    const body = $('pd-det-body');
    if (!modal || !body) return;
    openFlag = true;
    scrim?.classList.remove('hidden');
    modal.classList.remove('hidden');
    body.innerHTML = '<div class="proj-det-loading muted">Loading project details…</div>';
    try {
      const qs = projectId ? `?project_id=${encodeURIComponent(projectId)}` : '';
      const r = await fetch(`/api/project/details${qs}`);
      const d = await r.json();
      if (!r.ok || !d.ok) throw new Error(d.error || `HTTP ${r.status}`);
      if (openFlag) renderDetails(d);
    } catch (err) {
      if (openFlag) body.innerHTML = `<div class="proj-det-empty muted">Could not load project details: ${escapeHtml(err.message)}</div>`;
      toast?.(`Project details failed: ${err.message}`, 2400);
    }
  }

  function bindEvents() {
    $('pd-det-close')?.addEventListener('click', () => close());
    $('project-details-scrim')?.addEventListener('click', () => close());
  }

  return {
    bindEvents,
    open,
    close,
    isOpen: () => openFlag,
    isLightboxOpen: () => !$('project-lightbox')?.classList.contains('hidden'),
    closeLightbox,
  };
}
