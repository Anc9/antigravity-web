/* Antigravity Web 离线 Markdown 渲染与语法高亮模块（零外网 CDN） */
(function () {
  window.AgyModules = window.AgyModules || {};
  // --- 安全 HTML 转义 + 轻量离线语法高亮 ---
  function escHtml(s) {
    return String(s || "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function highlightCode(code, lang) {
    const l = (lang || "").toLowerCase();
    let s = escHtml(code);
    if (!s) return s;

    // Diff / Patch 专属单行着色（不再走通用关键字替换）
    if (l === "diff" || l === "patch") {
      return s
        .split("\n")
        .map((ln) => {
          if (/^(Index:|diff --git |===+|--- |\+\+\+ )/.test(ln)) return `<span class="tok-diff-file">${ln}</span>`;
          if (/^@@\s.*@@/.test(ln)) return `<span class="tok-diff-hunk">${ln}</span>`;
          if (ln.startsWith("+")) return `<span class="tok-diff-add">${ln}</span>`;
          if (ln.startsWith("-")) return `<span class="tok-diff-del">${ln}</span>`;
          return ln;
        })
        .join("\n");
    }

    // 所有高亮 Token 均通过唯一占位符 stash 保护，严防二次正则替换污染 HTML 属性（如 class="..."）
    const tokens = [];
    const stash = (cls, text) => {
      const id = tokens.length;
      tokens.push(`<span class="${cls}">${text}</span>`);
      return `\u0000T${id}\u0000`;
    };

    // JSON / JSONC 专属高亮：区分键名（tok-key）与字符串值（tok-str），正确处理转义引号与科学计数法
    if (l === "json" || l === "jsonc") {
      if (l === "jsonc") {
        s = s.replace(/(\/\*[\s\S]*?\*\/|\/\/[^\n]*)/g, (c) => stash("tok-com", c));
      }
      s = s.replace(/(&quot;(?:\\.|[^&\\]|&(?!quot;))*?&quot;)([ \t]*:)/g, (_, key, colon) => stash("tok-key", key) + colon);
      s = s.replace(/&quot;(?:\\.|[^&\\]|&(?!quot;))*?&quot;/g, (m) => stash("tok-str", m));
      s = s.replace(/(^|[^A-Za-z0-9_])(-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)(?![A-Za-z0-9_])/g, (_, pre, num) => pre + stash("tok-num", num));
      s = s.replace(/\b(true|false|null)\b/g, (m) => stash("tok-kw", m));
      s = s.replace(/\u0000T(\d+)\u0000/g, (_, idx) => tokens[Number(idx)]);
      return s;
    }

    // 1. 注释
    if (["py", "python", "sh", "bash", "ps1", "powershell", "yaml", "yml", "toml", "ini"].includes(l)) {
      s = s.replace(/(^|\s)(#[^\n]*)/g, (_, pre, c) => pre + stash("tok-com", c));
    } else if (["js", "ts", "javascript", "typescript", "c", "h", "cpp", "hpp", "go", "rust", "java", "css", "jsonc"].includes(l)) {
      s = s.replace(/(\/\*[\s\S]*?\*\/|\/\/[^\n]*)/g, (c) => stash("tok-com", c));
    }
    // 2. 字符串
    s = s.replace(/(&quot;(?:\\.|[^&]|&(?!quot;))*?&quot;|'(?:\\.|[^'\n])*?')/g, (m) => stash("tok-str", m));
    // 3. 数字与十六进制（同样 stash 保护，绝不再被后续正则触碰）
    s = s.replace(/\b(0x[0-9a-fA-F]+[uUlL]*|\d+(?:\.\d+)?[uUlLfF]*)\b/g, (m) => stash("tok-num", m));
    // 4. 关键字
    const kwRe = /\b(def|class|return|import|from|as|if|elif|else|for|while|try|except|finally|with|async|await|yield|pass|break|continue|True|False|None|const|let|var|function|export|default|new|typeof|switch|case|struct|enum|typedef|static|void|int|uint8_t|uint16_t|uint32_t|float|double|bool|true|false|null|undefined|foreach|param|echo|cd|curl|git|python|#define|#include|#if|#ifdef|#ifndef|#endif|#else)\b/g;
    s = s.replace(kwRe, (m) => stash("tok-kw", m));
    // 5. 函数调用名
    s = s.replace(/\b([A-Za-z_][A-Za-z0-9_]*)(?=\s*\()/g, (m) => stash("tok-fn", m));
    // 6. 统一还原全部已保护的 HTML Token
    s = s.replace(/\u0000T(\d+)\u0000/g, (_, idx) => tokens[Number(idx)]);
    return s;
  }

  function safeDecodeFileUri(uri) {
    // 兼容 file:///C:/...（Windows）与 file:///Users/...（POSIX 保留根斜杠），避免非法 % 序列抛异常
    const stripped = String(uri || "").replace(/^file:\/\//i, "");
    let decoded = stripped;
    try {
      decoded = decodeURIComponent(stripped);
    } catch {
      decoded = stripped;
    }
    if (/^\/[a-zA-Z]:[\\/]/.test(decoded)) {
      return decoded.slice(1);
    }
    return decoded;
  }

  function renderInline(text) {
    let s = escHtml(text);
    // 先保护行内代码（支持多反引号如 ```json``` 或 `` `foo` ``，避免内部星号/链接被二次解析）
    const inlineCodes = [];
    const stashInline = (inner) => {
      let body = inner;
      if (body.length >= 2 && body.startsWith(" ") && body.endsWith(" ") && /[^ ]/.test(body)) {
        body = body.slice(1, -1);
      }
      const id = inlineCodes.length;
      inlineCodes.push(`<code class="inline">${body}</code>`);
      return `\u0002IC_${id}\u0002`;
    };
    s = s.replace(/(`+)([^\n]+?)\1/g, (m, ticks, inner) => {
      // 确保内容不含同长度反引号碰撞，且非空
      if (!inner) return m;
      return stashInline(inner);
    });
    // 行内文件链接（官方风格无框纯内联链接 + 按语言自动配彩色微标；用 inline span 保证长文件名在中文括弧内自然随文折行不居中）
    s = s.replace(/\[([^\]]+)\]\((file:\/\/\/[^\s)]+)\)/g, (_, label, uri) => {
      const cleanPath = safeDecodeFileUri(uri);
      const lineMatch = cleanPath.match(/#(L\d+(?:-L\d+)?)$/i);
      const hasLineInLabel = lineMatch
        ? new RegExp(`(?:#|:|\\()${lineMatch[1]}(?:\\)|$)`, "i").test(label)
        : false;
      const display = (lineMatch && !hasLineInLabel) ? `${label} (${lineMatch[1]})` : label;
      const baseOnly = cleanPath.replace(/#.*$/, "");
      const lower = baseOnly.toLowerCase();
      let icoHtml = '<span class="f-ico doc"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M14.5 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V7.5L14.5 2Z"/><polyline points="14 2 14 8 20 8"/></svg></span>';
      if (/\.py$/.test(lower)) {
        icoHtml = '<span class="f-ico py"><svg viewBox="0 0 24 24" fill="none"><path d="M11.9 2.5C8.5 2.5 8.8 4 8.8 4v2.2h3.4v.7H6.8S4.2 6.6 4.2 10.6c0 4 2.2 3.8 2.2 3.8h1.3v-1.8s-.1-2.2 2.2-2.2h3.8s2.1 0 2.1-2V4.8s.3-2.3-3.9-2.3zm-1.9 1.4a.75.75 0 1 1 0 1.5.75.75 0 0 1 0-1.5z" fill="#3776ab"/><path d="M12.1 21.5c3.4 0 3.1-1.5 3.1-1.5v-2.2h-3.4v-.7h5.4s2.6.3 2.6-3.7c0-4-2.2-3.8-2.2-3.8h-1.3v1.8s.1 2.2-2.2 2.2h-3.8s-2.1 0-2.1 2v3.6s-.3 2.3 3.9 2.3zm1.9-1.4a.75.75 0 1 1 0-1.5.75.75 0 0 1 0 1.5z" fill="#e5b528"/></svg></span>';
      } else if (/\.(js|mjs|cjs|jsx)$/.test(lower)) {
        icoHtml = '<span class="f-ico js"><svg viewBox="0 0 24 24"><rect x="3" y="3" width="18" height="18" rx="3.5" fill="currentColor" fill-opacity="0.16" stroke="currentColor" stroke-width="1.6"/><text x="12" y="16" text-anchor="middle" font-size="9.5" font-weight="700" fill="currentColor" font-family="ui-sans-serif,system-ui">JS</text></svg></span>';
      } else if (/\.(ts|tsx)$/.test(lower)) {
        icoHtml = '<span class="f-ico ts"><svg viewBox="0 0 24 24"><rect x="3" y="3" width="18" height="18" rx="3.5" fill="currentColor" fill-opacity="0.16" stroke="currentColor" stroke-width="1.6"/><text x="12" y="16" text-anchor="middle" font-size="9.5" font-weight="700" fill="currentColor" font-family="ui-sans-serif,system-ui">TS</text></svg></span>';
      } else if (/\.(css|scss|less)$/.test(lower)) {
        icoHtml = '<span class="f-ico css"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><line x1="4" y1="9" x2="20" y2="9"/><line x1="4" y1="15" x2="20" y2="15"/><line x1="10" y1="3" x2="8" y2="21"/><line x1="16" y1="3" x2="14" y2="21"/></svg></span>';
      } else if (/\.(html|htm|xml|svg)$/.test(lower)) {
        icoHtml = '<span class="f-ico html"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="16 18 22 12 16 6"/><polyline points="8 6 2 12 8 18"/></svg></span>';
      } else if (/\.(json|jsonc|jsonl|yaml|yml)$/.test(lower)) {
        icoHtml = '<span class="f-ico json"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M8 3H7a2 2 0 0 0-2 2v5a2 2 0 0 1-2 2 2 2 0 0 1 2 2v5c0 1.1.9 2 2 2h1"/><path d="M16 21h1a2 2 0 0 0 2-2v-5c0-1.1.9-2 2-2a2 2 0 0 1-2-2V5a2 2 0 0 0-2-2h-1"/></svg></span>';
      } else if (/\.(md|markdown|txt)$/.test(lower)) {
        icoHtml = '<span class="f-ico doc"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round"><path d="M14.5 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V7.5L14.5 2Z"/><polyline points="14 2 14 8 20 8"/><line x1="8" y1="13" x2="16" y2="13"/><line x1="8" y1="17" x2="13" y2="17"/></svg></span>';
      } else if (/\.(c|h|cpp|hpp|go|rs|java|sh|ps1|bat|sql)$/.test(lower)) {
        icoHtml = '<span class="f-ico code"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><polyline points="16 18 22 12 16 6"/><polyline points="8 6 2 12 8 18"/><line x1="14" y1="4" x2="10" y2="20"/></svg></span>';
      } else if (!/\.[a-z0-9]{1,8}$/i.test(baseOnly)) {
        icoHtml = '<span class="f-ico dir"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M20 20a2 2 0 0 0 2-2V8a2 2 0 0 0-2-2h-7.9a2 2 0 0 1-1.69-.9L9.6 3.9A2 2 0 0 0 7.93 3H4a2 2 0 0 0-2 2v13a2 2 0 0 0 2 2Z"/></svg></span>';
      }
      return `<span role="button" tabindex="0" class="file-chip" data-file-path="${escHtml(cleanPath)}" title="${escHtml(cleanPath)}">${icoHtml}${display}</span>`;
    });
    // 行内会话引用链接 conversation://<uuid>
    s = s.replace(/\[([^\]]+)\]\((conversation:\/\/[^\s)]+)\)/g, (_, label, uri) => {
      const cid = uri.replace(/^conversation:\/\//, "").trim();
      return `<span role="button" tabindex="0" class="file-chip conv-ref-chip" data-conv-id="${escHtml(cid)}" title="切换到会话：${escHtml(cid)}"><span class="f-ico conv">↗</span>${label}</span>`;
    });
    // 网页链接（仅放行 http/https）
    s = s.replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, '<a href="$2" target="_blank" rel="noopener noreferrer">$1</a>');
    s = s.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
    s = s.replace(/\*([^*\n]+)\*/g, "<em>$1</em>");
    s = s.replace(/\u0002IC_(\d+)\u0002/g, (_, idx) => inlineCodes[Number(idx)]);
    return s;
  }

  function extractFencedCodeBlocks(src) {
    // 严格遵循 CommonMark 围栏规则：仅认行首 0-3 空格起头的 ```/~~~（支持 4+ 反引号嵌套），
    // 行内 ```json``` 绝不会误闭合外层围栏导致后续代码块全部错位
    const rawLines = src.split("\n");
    const codeBlocks = [];
    const outLines = [];
    let inFence = false;
    let fenceChar = "";
    let fenceLen = 0;
    let curLang = "text";
    let curBuf = [];

    for (let idx = 0; idx < rawLines.length; idx++) {
      const ln = rawLines[idx];
      if (!inFence) {
        const openM = ln.match(/^ {0,3}(`{3,}|~{3,})(.*)$/);
        if (openM) {
          const fence = openM[1];
          const info = openM[2] || "";
          // CommonMark §4.5：反引号围栏的 info 字符串不能包含反引号（行内 ```json``` 非围栏）
          if (!(fence[0] === "`" && info.includes("`"))) {
            inFence = true;
            fenceChar = fence[0];
            fenceLen = fence.length;
            const tok = info.trim().split(/\s+/)[0] || "";
            curLang = /^[a-zA-Z0-9_+#.-]+$/.test(tok) ? tok : "text";
            curBuf = [];
            continue;
          }
        }
        outLines.push(ln);
      } else {
        const closeM = ln.match(/^ {0,3}(`{3,}|~{3,})[ \t]*$/);
        if (closeM && closeM[1][0] === fenceChar && closeM[1].length >= fenceLen) {
          const cbIdx = codeBlocks.length;
          codeBlocks.push({ lang: curLang || "text", code: curBuf.join("\n") });
          outLines.push(`\u0001CB_${cbIdx}\u0001`);
          inFence = false;
          curBuf = [];
          continue;
        }
        curBuf.push(ln);
      }
    }

    // 兜底流式输出尚未闭合的代码块
    if (inFence) {
      const cbIdx = codeBlocks.length;
      codeBlocks.push({ lang: curLang || "text", code: curBuf.join("\n") });
      outLines.push(`\u0001CB_${cbIdx}\u0001`);
    }
    return { lines: outLines, codeBlocks };
  }

  function renderMarkdown(md) {
    const src = String(md || "").replace(/\r\n/g, "\n");
    const { lines, codeBlocks } = extractFencedCodeBlocks(src);
    const out = [];
    let i = 0;

    while (i < lines.length) {
      const startIdx = i;
      const line = lines[i];
      const trim = line.trim();

      const cbMatch = trim.match(/^\u0001CB_(\d+)\u0001$/);
      if (cbMatch) {
        const blk = codeBlocks[Number(cbMatch[1])];
        if (blk) {
          out.push(
            `<div class="code-block"><div class="code-head">` +
            `<span class="code-lang-wrap"><span class="mac-dots"><i></i><i></i><i></i></span><span>${escHtml(blk.lang)}</span></span>` +
            `<button type="button" class="copy-btn" data-copy-idx="${cbMatch[1]}">复制代码</button></div>` +
            `<pre><code>${highlightCode(blk.code, blk.lang)}</code></pre></div>`
          );
        }
        i++;
        continue;
      }

      if (!trim) { i++; continue; }

      const hm = line.match(/^(#{1,6})\s+(.+)$/);
      if (hm) {
        out.push(`<h${hm[1].length}>${renderInline(hm[2])}</h${hm[1].length}>`);
        i++;
        continue;
      }

      if (/^([-*_]){3,}$/.test(trim)) { out.push("<hr/>"); i++; continue; }

      if (trim.includes("|") && i + 1 < lines.length && /^\s*\|?[\s:-]+\|[\s|:-]*$/.test(lines[i + 1])) {
        const parseRow = (r) => r.trim().replace(/^\||\|$/g, "").split("|").map((c) => c.trim());
        const head = parseRow(line);
        i += 2;
        const bodyRows = [];
        while (i < lines.length && lines[i].includes("|") && lines[i].trim()) {
          bodyRows.push(parseRow(lines[i]));
          i++;
        }
        const th = head.map((c) => `<th>${renderInline(c)}</th>`).join("");
        const tb = bodyRows.map((r) => `<tr>${r.map((c) => `<td>${renderInline(c)}</td>`).join("")}</tr>`).join("");
        out.push(`<div class="md-table-wrap"><table><thead><tr>${th}</tr></thead><tbody>${tb}</tbody></table></div>`);
        continue;
      }

      // 递归解析 blockquote（支持内部列表、段落、表格、代码块及 GitHub Alerts）
      if (trim.startsWith(">")) {
        const qLines = [];
        while (i < lines.length && lines[i].trim().startsWith(">")) {
          qLines.push(lines[i].replace(/^\s*>\s?/, ""));
          i++;
        }
        let alertType = "";
        let alertLabel = "";
        if (qLines.length) {
          const am = qLines[0].trim().match(/^\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\]$/i);
          if (am) {
            alertType = am[1].toLowerCase();
            alertLabel = am[1].toUpperCase();
            qLines.shift();
          }
        }
        const sub = renderMarkdown(qLines.join("\n"));
        const subOffset = codeBlocks.length;
        sub.codeBlocks.forEach((b) => codeBlocks.push(b));
        const subHtml = sub.html.replace(/data-copy-idx="(\d+)"/g, (_, idx) => `data-copy-idx="${Number(idx) + subOffset}"`);
        if (alertType) {
          out.push(`<div class="md-alert ${alertType}"><div class="md-alert-title">${alertLabel}</div>${subHtml}</div>`);
        } else {
          out.push(`<blockquote>${subHtml}</blockquote>`);
        }
        continue;
      }

      // 无序列表（支持缩进子项与 GFM 任务复选框 - [x] / - [ ] / - [/]）
      if (/^\s*[-*•]\s+/.test(line)) {
        const items = [];
        while (i < lines.length && /^\s*[-*•]\s+/.test(lines[i])) {
          const rawLine = lines[i];
          const indent = rawLine.match(/^(\s*)/)[1].replace(/\t/g, "  ").length;
          const level = Math.min(3, Math.floor(indent / 2));
          const bodyTxt = rawLine.replace(/^\s*[-*•]\s+/, "");
          const taskM = bodyTxt.match(/^\[(x|X| |\/)\]\s+(.*)$/);
          const padStyle = level > 0 ? ` style="margin-left:${level * 18}px"` : "";
          if (taskM) {
            const flag = taskM[1];
            const cls = (flag === "x" || flag === "X") ? "done" : (flag === "/" ? "wip" : "");
            const sym = (flag === "x" || flag === "X") ? "✓" : (flag === "/" ? "·" : "");
            items.push(`<li class="task-item"${padStyle}><span class="task-box ${cls}">${sym}</span><span>${renderInline(taskM[2])}</span></li>`);
          } else {
            items.push(`<li${level > 0 ? ' class="sub-item"' : ""}${padStyle}>${renderInline(bodyTxt)}</li>`);
          }
          i++;
        }
        out.push(`<ul>${items.join("")}</ul>`);
        continue;
      }

      if (/^\s*\d+\.\s+/.test(line)) {
        const firstNum = Number(line.match(/^\s*(\d+)\./)[1]) || 1;
        const items = [];
        while (i < lines.length && /^\s*\d+\.\s+/.test(lines[i])) {
          const rawLine = lines[i];
          const indent = rawLine.match(/^(\s*)/)[1].replace(/\t/g, "  ").length;
          const level = Math.min(3, Math.floor(indent / 2));
          const padStyle = level > 0 ? ` style="margin-left:${level * 18}px"` : "";
          items.push(`<li${padStyle}>${renderInline(rawLine.replace(/^\s*\d+\.\s+/, ""))}</li>`);
          i++;
        }
        const startAttr = firstNum > 1 ? ` start="${firstNum}"` : "";
        out.push(`<ol${startAttr}>${items.join("")}</ol>`);
        continue;
      }

      const pLines = [];
      while (
        i < lines.length &&
        lines[i].trim() &&
        !/^(#{1,6}\s|\u0001CB_|>|\s*[-*•]\s|\s*\d+\.\s|[-*_]{3,}$)/.test(lines[i].trim())
      ) {
        pLines.push(renderInline(lines[i]));
        i++;
      }
      // 数学兜底推进：无论任何异常字符或残缺标记，确保单轮必然推进，永不死循环
      if (i === startIdx) {
        pLines.push(renderInline(lines[i]));
        i++;
      }
      if (pLines.length) {
        out.push(`<p>${pLines.join("<br/>")}</p>`);
      }
    }

    return { html: out.join(""), codeBlocks };
  }

  window.AgyModules.markdown = {
    escHtml,
    highlightCode,
    safeDecodeFileUri,
    renderInline,
    extractFencedCodeBlocks,
    renderMarkdown,
  };
})();
