/* Slack-style emoji in text boxes: ":fir" suggests, ":fire:" replaces. */
(() => {
  const MAX_SUGGESTIONS = 8;
  // A colon inside a word, time or link ("10:30", "https://") is not an emoji.
  const TYPING = /(?:^|[^\w:]):([\w+-]{2,})$/;
  const FINISHED = /(?:^|[^\w:]):([\w+-]+):$/;

  const normalise = (name) => name.toLowerCase().replaceAll("-", "_");
  const emojis = window.wingmanEmoji.trim().split("\n").map((line) => {
    const [symbol, ...names] = line.split(" ");
    return { symbol, names, keys: names.map(normalise) };
  });
  const byName = new Map();
  for (const { symbol, keys } of emojis) {
    for (const key of keys) if (!byName.has(key)) byName.set(key, symbol);
  }

  function rank(key, query) {
    if (key === query) return 0;
    if (key.startsWith(query)) return 1;
    if (key.includes(`_${query}`)) return 2;
    return query.length > 2 && key.includes(query) ? 3 : Infinity;
  }

  function search(text) {
    const query = normalise(text);
    return emojis
      .map(({ symbol, names, keys }) => {
        const ranks = keys.map((key) => rank(key, query));
        const best = Math.min(...ranks);
        return { symbol, best, name: names[ranks.indexOf(best)] };
      })
      .filter(({ best }) => best < Infinity)
      .sort((a, b) => a.best - b.best)
      .slice(0, MAX_SUGGESTIONS);
  }

  const list = document.createElement("ul");
  list.id = "emoji-suggestions";
  list.className = "emoji-suggestions";
  list.setAttribute("role", "listbox");
  list.setAttribute("aria-label", "Emoji suggestions");
  list.hidden = true;
  document.body.append(list);

  let box = null;
  let matches = [];
  let selected = 0;
  let queryLength = 0;

  function close() {
    if (!box) return;
    list.hidden = true;
    box.removeAttribute("aria-controls");
    box.removeAttribute("aria-activedescendant");
    box = null;
  }

  function select(index) {
    selected = (index + matches.length) % matches.length;
    [...list.children].forEach((item, position) => {
      item.setAttribute("aria-selected", String(position === selected));
    });
    list.children[selected].scrollIntoView({ block: "nearest" });
    box.setAttribute("aria-activedescendant", `emoji-suggestion-${selected}`);
  }

  // A text box cannot report where its cursor is on screen, so lay the same text
  // out in a hidden copy and measure that.
  function cursorPosition(textarea, index) {
    const style = getComputedStyle(textarea);
    const copy = document.createElement("div");
    for (const property of [
      "boxSizing", "borderWidth", "borderStyle", "padding", "font",
      "letterSpacing", "lineHeight", "textIndent", "tabSize",
    ]) copy.style[property] = style[property];
    Object.assign(copy.style, {
      position: "fixed", top: "0", left: "0", visibility: "hidden",
      whiteSpace: "pre-wrap", overflowWrap: "break-word",
      width: `${textarea.clientWidth
        + parseFloat(style.borderLeftWidth) + parseFloat(style.borderRightWidth)}px`,
    });
    const marker = document.createElement("span");
    marker.textContent = "\u200b";
    copy.append(textarea.value.slice(0, index), marker);
    document.body.append(copy);
    const point = marker.getBoundingClientRect();
    copy.remove();
    const bounds = textarea.getBoundingClientRect();
    return {
      left: bounds.left + point.left - textarea.scrollLeft,
      top: bounds.top + point.top - textarea.scrollTop,
      bottom: bounds.top + point.bottom - textarea.scrollTop,
    };
  }

  function open(textarea, found, typed) {
    if (box !== textarea) close();
    box = textarea;
    matches = found;
    queryLength = typed.length + 1;
    list.replaceChildren(...found.map(({ symbol, name }, index) => {
      const item = document.createElement("li");
      item.id = `emoji-suggestion-${index}`;
      item.setAttribute("role", "option");
      const icon = document.createElement("span");
      icon.className = "emoji-suggestion-symbol";
      icon.textContent = symbol;
      const label = document.createElement("span");
      label.textContent = `:${name}:`;
      item.append(icon, label);
      // Keep the cursor in the text box while the mouse picks.
      item.addEventListener("mousedown", (event) => event.preventDefault());
      item.addEventListener("click", () => accept(index));
      return item;
    }));
    list.hidden = false;
    box.setAttribute("aria-controls", list.id);
    select(0);

    const cursor = cursorPosition(textarea, textarea.selectionStart - queryLength);
    const { offsetWidth: width, offsetHeight: height } = list;
    const below = cursor.bottom + 6;
    const fitsBelow = below + height <= window.innerHeight - 8;
    list.style.top = `${fitsBelow ? below : Math.max(8, cursor.top - height - 6)}px`;
    list.style.left = `${Math.max(8, Math.min(cursor.left, window.innerWidth - width - 8))}px`;
  }

  function replaceBeforeCursor(textarea, length, symbol) {
    const end = textarea.selectionStart;
    textarea.setSelectionRange(end - length, end);
    // Unlike setting the value, this keeps undo working and saves the draft.
    if (!document.execCommand("insertText", false, symbol)) {
      textarea.setRangeText(symbol, end - length, end, "end");
      textarea.dispatchEvent(new Event("input", { bubbles: true }));
    }
  }

  function accept(index) {
    const textarea = box;
    const { symbol } = matches[index];
    const length = queryLength;
    close();
    replaceBeforeCursor(textarea, length, symbol);
  }

  document.addEventListener("input", (event) => {
    const textarea = event.target;
    if (!(textarea instanceof HTMLTextAreaElement) || event.isComposing) return;
    const inserting = !event.inputType || event.inputType.startsWith("insert");
    const cursor = textarea.selectionStart;
    if (cursor !== textarea.selectionEnd) return close();
    const before = textarea.value.slice(0, cursor);

    // Only while typing, so undoing a replacement does not redo it.
    const finished = inserting && before.match(FINISHED)?.[1];
    if (finished) {
      const symbol = byName.get(normalise(finished));
      close();
      if (symbol) replaceBeforeCursor(textarea, finished.length + 2, symbol);
      return;
    }
    const typed = before.match(TYPING)?.[1];
    const found = typed ? search(typed) : [];
    if (found.length) open(textarea, found, typed);
    else close();
  });

  // Runs before the page's own shortcuts, so Escape closes the list first.
  document.addEventListener("keydown", (event) => {
    if (!box || event.isComposing) return;
    if (event.ctrlKey || event.metaKey || event.altKey || event.shiftKey) return;
    if (event.key === "ArrowDown") select(selected + 1);
    else if (event.key === "ArrowUp") select(selected - 1);
    else if (event.key === "Enter" || event.key === "Tab") accept(selected);
    else if (event.key === "Escape") close();
    else {
      if (["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) close();
      return;
    }
    event.preventDefault();
    event.stopImmediatePropagation();
  }, true);

  document.addEventListener("focusout", close);
  document.addEventListener("submit", close, true);
  document.addEventListener("mousedown", (event) => {
    if (!list.contains(event.target)) close();
  });
  document.addEventListener("scroll", (event) => {
    if (event.target !== list) close();
  }, true);
  window.addEventListener("resize", close);
})();
