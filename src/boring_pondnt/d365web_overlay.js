(function (operation, args, site) {
  // Retain display state only in this D365 document. It has no application controls.
  if (location.origin !== site || location.href === 'about:blank') return null;
  let overlay = document.__pondntActionOverlay;
  const fresh = !overlay?.host.isConnected;
  if (fresh && operation !== 'start' && operation !== 'finish') return null;
  if (fresh) {
    const host = document.createElement('div');
    host.setAttribute('aria-hidden', 'true');
    host.inert = true;
    host.style.cssText = 'all:initial;position:fixed;inset:0;pointer-events:none;z-index:2147483647';
    const shadow = host.attachShadow({mode: 'closed'});
    const style = document.createElement('style');
    style.textContent = `
      :host, * { pointer-events:none; box-sizing:border-box; }
      .banner, .caption { color:white; font:15px/1.35 "Segoe UI",sans-serif; text-shadow:0 1px 3px #08141c; }
      .banner { position:absolute; bottom:12px; right:12px; width:min(340px,calc(100% - 24px));
        padding:10px 12px; border-radius:6px; background:rgb(8 20 28 / 50%); }
      .actor { font-weight:600; overflow-wrap:anywhere; }
      .status { font-size:13px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
      .status::before { content:''; display:inline-block; width:7px; height:7px; margin-right:6px;
        border-radius:50%; background:#edb75f; vertical-align:1px; }
      .status[data-result=ok]::before { background:#79d3ac; }
      .status[data-result=failed]::before { background:#ff938e; }
      .status[data-result=idle]::before { background:#d1d8dc; }
      .history { position:relative; height:108px; overflow:hidden; perspective:240px; perspective-origin:50% 0; }
      .entry { position:absolute; inset:auto 0 0; min-height:24px; text-align:center;
        border-bottom:1px solid #fff3; overflow:hidden; text-overflow:ellipsis; white-space:nowrap;
        transform-origin:50% 100%; transition:transform 680ms ease-out,opacity 680ms ease-out; }
      .marker { position:absolute; border:2px solid #e8ad57; border-radius:50%; }
      .caption { position:absolute; padding:3px 7px; background:#20313b; border-radius:3px;
        max-width:calc(100% - 8px); overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
      [data-result=ok] { border-color:#4fe6a2; }
      [data-result=failed] { border-color:#ff8177; }
      [hidden] { display:none !important; }
      @media (prefers-reduced-motion: reduce) { .entry { transition:none; } }
    `;
    const banner = document.createElement('aside');
    banner.className = 'banner';
    const label = document.createElement('div');
    label.className = 'actor';
    const history = document.createElement('div');
    history.className = 'history';
    const status = document.createElement('div');
    status.className = 'status';
    banner.append(label, history, status);
    const marker = document.createElement('div');
    marker.className = 'marker';
    const caption = document.createElement('div');
    caption.className = 'caption';
    shadow.append(style, banner, marker, caption);
    document.documentElement.append(host);
    marker.hidden = caption.hidden = true;
    overlay = document.__pondntActionOverlay = {host, label, history, status, marker, caption,
      target:null, tints:[], tintSurface:null, timer:null, idleTimer:null, elapsedTimer:null};
  }

  const {host, label, history, status, marker, caption} = overlay;
  const interactive = 'button, input:not([type=hidden]), textarea, select, a[href], [contenteditable=true], ' +
    '[role=button], [role=checkbox], [role=radio], [role=switch], [role=tab], [role=combobox]';
  const gridCell = 'td, [role=cell], [role=gridcell]';

  function targetAt(target) {
    if (!target) return null;
    const hit = document.elementFromPoint(target.x, target.y);
    if (target.kind === 'point') {
      if (overlay.point?.hit !== hit) return null;
      return hit?.closest(interactive + ', ' + gridCell) || overlay.point;
    }
    if (target.kind === 'row') return hit?.closest('[role=row]') || null;
    if (target.kind === 'cell') return hit?.closest(gridCell) || null;
    if (target.kind === 'tree') {
      if (hit?.closest('[role=treeitem]')?.getAttribute('data-dyn-id') !== target.id) return null;
      return hit instanceof HTMLElement ? hit : hit.closest('svg')?.parentElement;
    }
    if (target.kind === 'focus') {
      const focused = document.activeElement;
      return focused !== document.body && (focused === hit || focused?.contains(hit)) ? focused : null;
    }
    if (target.id) {
      const node = document.getElementById(target.id);
      return node?.contains(hit) ? node : null;
    }
    for (let node = hit; node; node = node.parentElement) {
      if (node.getAttribute('data-dyn-controlname') === target.control) return node;
    }
    return null;
  }

  function surfaceAt(target, hint) {
    if (!(target instanceof HTMLElement) || hint?.kind === 'row') return null;
    const hit = document.elementFromPoint(hint.x, hint.y);
    const surface = hit?.closest(interactive + ', ' + gridCell);
    return surface instanceof HTMLElement && target.contains(surface) ? surface : target;
  }

  function cancelTints() {
    for (const {animation} of overlay.tints) animation.cancel();
    overlay.tints = [];
    overlay.tintSurface = null;
  }

  const lightTints = {busy:'rgb(249, 218, 145)', ok:'rgb(161, 225, 175)', failed:'rgb(249, 189, 185)'};
  const darkTints = {busy:'rgb(112, 78, 20)', ok:'rgb(36, 90, 50)', failed:'rgb(122, 54, 51)'};

  function tintElement(element, result) {
    const style = getComputedStyle(element);
    const rgb = style.color.match(/^rgba?\((\d+), (\d+), (\d+)/);
    const lightText = rgb && (0.2126 * rgb[1] + 0.7152 * rgb[2] + 0.0722 * rgb[3]) > 145;
    const palette = lightText ? darkTints : lightTints;
    const color = palette[result] || palette.busy;
    const timing = {duration:1500, fill:'backwards'};
    if (style.backgroundImage === 'none') {
      const animation = element.animate([{backgroundColor:color}, {backgroundColor:color}], timing);
      if (getComputedStyle(element).backgroundColor === color) {
        overlay.tints.push({element, animation});
        return;
      }
      animation.cancel();
    }
    // A native background image or important declaration can cover the background colour.
    const inset = 'inset 0 0 0 999px ' + color.replace('rgb(', 'rgba(').replace(')', ', 0.6)');
    const shadow = style.boxShadow === 'none' ? inset : style.boxShadow + ', ' + inset;
    const animation = element.animate([{boxShadow:shadow}, {boxShadow:shadow}], timing);
    overlay.tints.push({element, animation});
  }

  function tintTarget(target, hint, result) {
    if (!(target instanceof HTMLElement) || matchMedia('(forced-colors: active)').matches) return;
    if (hint.kind === 'row') {
      // D365 grid cells can paint opaque backgrounds over the row.
      const cells = Array.from(target.querySelectorAll(gridCell))
        .filter(cell => cell.closest('[role=row]') === target && cell.getClientRects().length);
      for (const cell of cells.length ? cells : [target]) {
        tintElement(cell, result);
        for (const editor of cell.querySelectorAll('input:not([type=hidden]), textarea, select, [contenteditable=true]')) {
          if (editor.getClientRects().length) tintElement(editor, result);
        }
      }
      return;
    }
    overlay.tintSurface = surfaceAt(target, hint);
    if (overlay.tintSurface) tintElement(overlay.tintSurface, result);
  }

  function showTints(visible) {
    for (const {element, animation} of overlay.tints) {
      animation.effect.target = visible && element.isConnected ? element : null;
    }
  }

  function place(target, hint, result) {
    const rect = target.getBoundingClientRect();
    const left = Math.max(0, rect.left);
    const top = Math.max(0, rect.top);
    const right = Math.min(innerWidth, rect.right);
    const bottom = Math.min(innerHeight, rect.bottom);
    if (left >= right || top >= bottom) return false;
    marker.hidden = target !== overlay.point;
    if (marker.hidden) {
      tintTarget(target, hint, result);
    } else {
      Object.assign(marker.style, {left: left + 'px', top: top + 'px',
        width: (right - left) + 'px', height: (bottom - top) + 'px'});
    }
    caption.hidden = false;
    caption.style.left = Math.max(4, Math.min(left, innerWidth - caption.offsetWidth - 4)) + 'px';
    const y = top - caption.offsetHeight - 5;
    caption.style.top = (y >= 0 ? y : Math.min(bottom + 5, innerHeight - caption.offsetHeight)) + 'px';
    return true;
  }

  function showActivity(context) {
    clearTimeout(overlay.idleTimer);
    label.textContent = [context.lane, context.actor].filter(Boolean).join(' · ');
    history.hidden = false;
  }

  function paintStatus(context, description, started) {
    clearInterval(overlay.elapsedTimer);
    const update = () => {
      const elapsed = started == null ? 0 : Math.floor((performance.now() - started) / 1000);
      status.textContent = [context.progress, description, elapsed ? elapsed + ' s' : '', context.note]
        .filter(Boolean).join(' · ');
    };
    update();
    if (started != null) overlay.elapsedTimer = setInterval(update, 1000);
  }

  function append(text, animate = false) {
    const item = document.createElement('div');
    item.className = 'entry';
    item.textContent = text;
    if (animate) {
      item.style.opacity = '0';
      item.style.transform = 'translateY(12px)';
    }
    history.append(item);
    if (animate) item.getBoundingClientRect();  // Commit the starting position before moving the rows.
    Array.from(history.children).reverse().forEach((line, age) => {
      if (age > 4) {
        line.remove();
        return;
      }
      line.style.opacity = [1, .84, .65, .49, .34][age];
      line.style.transform = 'translateY(-' + [0, 27, 51, 72, 90][age] + 'px) scale(' +
        (1 - age * .09) + ') rotateX(' + age * 8 + 'deg)';
    });
  }

  function useTarget(target) {
    if (target?.kind === 'point') {
      const {x, y} = target;
      overlay.point = {isConnected: true, hit:document.elementFromPoint(x, y), getBoundingClientRect: () =>
        ({left:x - 7, top:y - 7, right:x + 7, bottom:y + 7})};
    }
    overlay.target = targetAt(target);
    return Boolean(overlay.target && place(overlay.target, target));
  }

  switch (operation) {
    case 'start': {
      const [context, text, target, previous] = args;
      clearTimeout(overlay.timer);
      cancelTints();
      showActivity(context);
      status.dataset.result = 'busy';
      paintStatus(context, 'Acting', performance.now());
      marker.hidden = caption.hidden = true;
      marker.removeAttribute('data-result');
      if (fresh) previous.forEach(line => append(line));
      append(text, true);
      caption.textContent = text;
      return useTarget(target);
    }
    case 'sameTarget':
      return Boolean(overlay.target?.isConnected && targetAt(args[0]) === overlay.target &&
        (!overlay.tintSurface || surfaceAt(overlay.target, args[0]) === overlay.tintSurface));
    case 'retarget':
      cancelTints();
      marker.hidden = caption.hidden = true;
      return useTarget(args[0]);
    case 'finish': {
      const [context, result, description, target, previous] = args;
      if (fresh) previous.forEach(line => append(line));
      showActivity(context);
      status.dataset.result = result;
      paintStatus(context, description, null);
      marker.dataset.result = result;
      cancelTints();
      if (!overlay.target?.isConnected || targetAt(target) !== overlay.target || !place(overlay.target, target, result)) {
        marker.hidden = caption.hidden = true;
      }
      clearTimeout(overlay.timer);
      overlay.timer = setTimeout(() => { marker.hidden = caption.hidden = true; }, 1500);
      const since = new Intl.DateTimeFormat(undefined, {hour:'2-digit', minute:'2-digit'}).format(new Date());
      overlay.idleTimer = setTimeout(() => {
        label.textContent = context.lane;
        history.hidden = true;
        status.dataset.result = 'idle';
        status.textContent = 'Idle since ' + since;
      }, context.idleSeconds * 1000);
      return true;
    }
    case 'clear':
      cancelTints();
      clearTimeout(overlay.timer);
      clearTimeout(overlay.idleTimer);
      clearInterval(overlay.elapsedTimer);
      host.remove();
      delete document.__pondntActionOverlay;
      return null;
    case 'capture':
      host.style.visibility = args[0] ? 'visible' : 'hidden';
      showTints(args[0]);
      return new Promise(resolve => {
        const deadline = setTimeout(resolve, 100);
        requestAnimationFrame(() => requestAnimationFrame(() => { clearTimeout(deadline); resolve(); }));
      });
    case 'restore':
      host.style.visibility = 'visible';
      showTints(true);
      return null;
    default:
      return null;
  }
})
