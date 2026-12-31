/* Agents answer in Markdown with some HTML in it. markdown-it (dist/) parses it as
   CommonMark, with tables and strikethrough; DOMPurify (dist/) keeps the tags and
   attributes listed here and nothing else; and what is left is finished as DOM nodes:
   links, pictures from the artefact share, copy buttons. No request leaves for an address
   in the text but a picture's, and that only where `image` allows it. Both libraries are
   built (scripts/build_dashboard.py); a page loaded before they were shows plain text. */
(() => {
  const TAGS =
    "a abbr b blockquote br caption cite code dd del details dfn div dl dt em figcaption figure " +
    "h1 h2 h3 h4 h5 h6 hr i img ins kbd li mark ol p pre q s samp small span strong sub summary " +
    "sup table tbody td tfoot th thead tr u ul var";
  // No `class`, `id` or `style`: the page's own styles and scripts go by those.
  const ATTRIBUTES =
    "align alt colspan height href open reversed rowspan src start title value width data-md-open";
  const FORBIDDEN = new RegExp(`<(?!/?(?:${TAGS.replaceAll(" ", "|")})(?=[\\s/>]))`, "gi");
  const WEB = /^https?:\/\/[^\s]+$/i;
  function node(tag, text, className) {
    const element = document.createElement(tag);
    if (text !== undefined) element.textContent = text;
    if (className) element.className = className;
    return element;
  }

  // Agents put the commands they suggest in fenced blocks; the button copies one whole.
  const COPY_ICON = "M9 9h11v11H9zM5 15H4V4h11v1";
  const COPIED_ICON = "M4 12.5l5 5L20 6.5";
  function copyButton(code) {
    const button = node("button", undefined, "md-copy");
    button.type = "button";
    const icon = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    icon.setAttribute("viewBox", "0 0 24 24");
    icon.setAttribute("aria-hidden", "true");
    icon.setAttribute("focusable", "false");
    const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
    icon.append(path);
    button.append(icon);
    let timer;
    const show = (label, copied) => {
      path.setAttribute("d", copied ? COPIED_ICON : COPY_ICON);
      button.classList.toggle("md-copied", copied);
      button.setAttribute("aria-label", label);
      button.title = label;
    };
    show("Copy code", false);
    button.onclick = async () => {
      try {
        await navigator.clipboard.writeText(code.textContent.replace(/\n$/, ""));
        show("Copied", true);
      } catch {
        // No clipboard here (a plain-http address, or permission refused): select the
        // block, so the usual copy shortcut or menu takes it.
        getSelection().selectAllChildren(code);
        show("Selected: copy it from here", false);
      }
      // Cleared here, after the wait, so a second click's timer replaces the first's.
      clearTimeout(timer);
      timer = setTimeout(() => show("Copy code", false), 2000);
    };
    return button;
  }

  // A sanitizer drops the tags it does not know, and with them what the agent said:
  // "replace <path>" would read "replace". Those are shown as they were written instead.
  function visible(html) {
    return html.replace(FORBIDDEN, "&lt;");
  }
  function parser() {
    // Single line breaks are kept, as agents write them to be read.
    const md = window.markdownit({ html: true, linkify: true, breaks: true });
    // Only full web addresses become links: `setup.py` and `a@b.c` are not.
    md.linkify.set({ fuzzyLink: false, fuzzyEmail: false, fuzzyIP: false });
    for (const schema of ["ftp:", "mailto:", "//"]) md.linkify.add(schema, null);
    const { rules, utils } = Object.assign(md.renderer, { utils: md.utils });
    rules.html_inline = (tokens, index) => visible(tokens[index].content);
    rules.html_block = (tokens, index) => {
      const html = visible(tokens[index].content);
      return html.includes("<") ? html : `<p>${html.trim().replaceAll("\n", "<br>")}</p>`;
    };
    rules.fence = (tokens, index, options, env) => {
      const token = tokens[index];
      // A block left open was cut off by clipping: its end is not the agent's text.
      const [first, end] = token.map;
      const closed = end - first > 1 && env.lines[end - 1].trimEnd().endsWith(token.markup);
      const code = utils.escapeHtml(token.content.replace(/\n$/, ""));
      return `<pre${closed ? "" : ' data-md-open="1"'}><code>${code}</code></pre>\n`;
    };
    md.core.ruler.push("transcript", (state) => {
      for (const token of state.tokens) {
        // The viewer's own headings are h2: a reply's come below them.
        if (token.type === "heading_open" || token.type === "heading_close")
          token.tag = `h${Math.min(6, Number(token.tag.slice(1)) + 2)}`;
        // Inline styles are refused by the page's security policy; `align` is not a style.
        const style = token.type === "th_open" || token.type === "td_open" ? token.attrs : null;
        if (style) token.attrs = style.map(([, value]) => ["align", value.replace(/^.*:/, "")]);
      }
    });
    return md;
  }
  function sanitizer() {
    const purify = window.DOMPurify(window);
    // Addresses are set aside before the nodes reach this document, where a picture
    // would be requested at once; `finish` gives back the ones it accepts.
    purify.addHook("afterSanitizeAttributes", (element) => {
      const name = { A: "href", IMG: "src" }[element.nodeName];
      if (!name) return;
      const address = element.getAttribute(name);
      element.removeAttribute(name);
      if (address) element.setAttribute("data-md-address", address);
    });
    const options = {
      ALLOWED_TAGS: TAGS.split(" "),
      ALLOWED_ATTR: ATTRIBUTES.split(" "),
      ALLOW_DATA_ATTR: false,
      ALLOW_ARIA_ATTR: false,
      RETURN_DOM_FRAGMENT: true,
    };
    return (html) => purify.sanitize(html, options);
  }
  function taken(element) {
    const address = element.getAttribute("data-md-address") || "";
    element.removeAttribute("data-md-address");
    return address;
  }
  // Whether `element` has its line to itself.
  function alone(element) {
    const edge = (side) => {
      let next = element[side];
      while (next?.nodeType === Node.TEXT_NODE && !next.data.trim()) next = next[side];
      return !next || next.nodeName === "BR";
    };
    return edge("previousSibling") && edge("nextSibling");
  }

  // `image(url)` is the address to load a picture from, or null where it may not be shown;
  // `hold(update)` makes a change that resizes the page without moving the reader.
  window.transcriptMarkdown = ({ image, external, hold }) => {
    if (!window.markdownit || !window.DOMPurify)
      return (text, className) => {
        const root = node("div", undefined, className);
        root.append(node("div", String(text), "md-plain"));
        return root;
      };
    const md = parser();
    const clean = sanitizer();

    // A picture, linked to its file; one that may not be shown is only the link.
    function picture(url, alt, width, linked) {
      const label = alt || url.split("/").pop() || url;
      const holder = linked ? node("span", label) : external(label, url);
      const source = image(url);
      if (!source) return holder;
      const shown = node("img", undefined, "md-loading");
      shown.alt = label;
      shown.loading = "lazy";
      shown.decoding = "async";
      shown.referrerPolicy = "no-referrer";
      if (/^[1-9]\d{0,3}$/.test(width || "")) shown.width = Number(width);
      // It has a fixed size until then, so what the reader sees can be held in place.
      shown.onload = () => hold(() => shown.classList.remove("md-loading"));
      shown.onerror = () =>
        hold(() => {
          holder.classList.remove("md-image");
          holder.replaceChildren(`${label} (image not available)`);
        });
      shown.src = source;
      holder.classList.add("md-image");
      holder.replaceChildren(shown);
      return holder;
    }
    // A file on the agent's machine, or anything else a browser here cannot open: what
    // the agent called it, and where it says it is.
    function unreachable(label, address) {
      const element = node("span");
      element.append(...label);
      if (address && element.textContent !== address)
        element.append(element.textContent ? " " : "", node("code", address));
      return element;
    }
    function finish(root) {
      for (const element of root.querySelectorAll("img")) {
        const address = taken(element);
        const alt = element.getAttribute("alt") || "";
        if (WEB.test(address))
          element.replaceWith(
            picture(address, alt, element.getAttribute("width"), Boolean(element.closest("a"))),
          );
        else if (address.startsWith("data:"))
          element.replaceWith(unreachable([alt || "Image"], "embedded, not shown"));
        else element.replaceWith(unreachable([alt], address));
      }
      for (const element of root.querySelectorAll("a")) {
        if (!element.hasAttribute("data-md-address") && element.hasAttribute("href")) continue;
        const address = taken(element);
        if (!WEB.test(address)) {
          element.replaceWith(unreachable(element.childNodes, address));
          continue;
        }
        const link = external("", address);
        if (element.title) link.title = element.title;
        // Agents hand over a file as its address on a line of its own: a picture is shown.
        if (WEB.test(element.textContent) && image(address) && alone(element))
          element.replaceWith(picture(address));
        else {
          link.append(...element.childNodes);
          element.replaceWith(link);
        }
      }
      for (const pre of root.querySelectorAll("pre")) {
        // The button sits beside the block, not in it, so it stays put as the block scrolls.
        const block = node("div", undefined, "md-code");
        const open = pre.hasAttribute("data-md-open");
        pre.removeAttribute("data-md-open");
        pre.replaceWith(block);
        block.append(pre);
        if (!open) block.append(copyButton(pre.querySelector("code") || pre));
      }
      for (const table of root.querySelectorAll("table")) {
        const wrap = node("div", undefined, "md-table");
        table.replaceWith(wrap);
        wrap.append(table);
      }
      return root;
    }
    return (text, className) => {
      const root = node("div", undefined, className);
      const source = String(text).replace(/\r\n?/g, "\n");
      root.append(finish(clean(md.render(source, { lines: source.split("\n") }))));
      return root;
    };
  };
})();
