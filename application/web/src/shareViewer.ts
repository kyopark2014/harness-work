import mermaid from "mermaid";

/** Match note Preview / MermaidBlock — not the vault UI font. */
const MERMAID_FONT =
  '-apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif';

function lightScheme(): boolean {
  return window.matchMedia("(prefers-color-scheme: light)").matches;
}

function escapeHtml(text: string): string {
  return text
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;");
}

/** Prefer viewBox pixel size so CSS can size without stretching to 100%. */
function normalizeMermaidSvg(raw: string): string {
  const doc = new DOMParser().parseFromString(raw, "image/svg+xml");
  const el = doc.documentElement;
  if (!el || el.querySelector("parsererror")) return raw;

  const vb = el.getAttribute("viewBox")?.trim().split(/[\s,]+/).map(Number);
  if (vb && vb.length === 4 && vb[2]! > 0 && vb[3]! > 0) {
    el.setAttribute("width", String(Math.ceil(vb[2]!)));
    el.setAttribute("height", String(Math.ceil(vb[3]!)));
  } else {
    const w = el.getAttribute("width");
    if (w === "100%" || w?.endsWith("%")) el.removeAttribute("width");
  }
  el.style.removeProperty("max-width");
  el.style.removeProperty("width");
  el.style.removeProperty("height");
  return new XMLSerializer().serializeToString(el);
}

function configureMermaid(): void {
  mermaid.initialize({
    startOnLoad: false,
    securityLevel: "strict",
    theme: lightScheme() ? "classic" : "classic-dark",
    fontFamily: MERMAID_FONT,
    themeVariables: {
      fontFamily: MERMAID_FONT,
      fontSize: "14px",
    },
    flowchart: {
      useMaxWidth: false,
      padding: 12,
      nodeSpacing: 36,
      rankSpacing: 36,
    },
    sequence: { useMaxWidth: false },
    class: { useMaxWidth: false },
    state: { useMaxWidth: false },
    er: { useMaxWidth: false },
    gantt: { useMaxWidth: false },
    pie: { useMaxWidth: false },
    journey: { useMaxWidth: false },
    timeline: { useMaxWidth: false },
    gitGraph: { useMaxWidth: false },
    mindmap: { useMaxWidth: false },
    quadrantChart: { useMaxWidth: false },
    xyChart: { useMaxWidth: false },
    block: { useMaxWidth: false },
    architecture: { useMaxWidth: false },
  });
}

async function renderMermaidBlocks(): Promise<void> {
  const codes = Array.from(
    document.querySelectorAll<HTMLElement>("pre > code.language-mermaid"),
  );
  if (codes.length === 0) return;

  configureMermaid();
  let index = 0;
  for (const code of codes) {
    const pre = code.parentElement;
    if (!(pre instanceof HTMLElement)) continue;
    const source = (code.textContent || "").replace(/\n$/, "").trim();
    const host = document.createElement("div");
    host.className = "mermaid-block mermaid-loading";
    host.setAttribute("aria-busy", "true");
    host.textContent = "다이어그램 렌더링 중…";
    pre.replaceWith(host);
    if (!source) {
      host.remove();
      continue;
    }
    try {
      const id = `share-mermaid-${index++}-${Math.random().toString(36).slice(2, 8)}`;
      const { svg } = await mermaid.render(id, source);
      host.className = "mermaid-block";
      host.removeAttribute("aria-busy");
      host.setAttribute("role", "img");
      host.setAttribute("aria-label", "Mermaid diagram");
      host.innerHTML = normalizeMermaidSvg(svg);
    } catch (err) {
      const message = err instanceof Error ? err.message : "Mermaid render failed";
      host.className = "mermaid-block mermaid-error";
      host.removeAttribute("aria-busy");
      host.setAttribute("role", "alert");
      host.innerHTML =
        `<p class="mermaid-error-msg">Mermaid 렌더 실패: ${escapeHtml(message)}</p>` +
        `<pre><code>${escapeHtml(source)}</code></pre>`;
    }
  }
}

void renderMermaidBlocks();
