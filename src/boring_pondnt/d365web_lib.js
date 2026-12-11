(function (op, a, secretNamePattern) {
  const GRID = '[data-dyn-role=ReactList], [data-dyn-role=Grid]';
  const DIALOG = '[role=dialog], [role=alertdialog]';
  const TAB_ROLES = new Set(['AppBarTab', 'TabPage', 'SectionPage', 'Tab', 'PivotItem']);
  const TAB = Array.from(TAB_ROLES, r => '[data-dyn-role=' + r + ']').join(',');
  const FIELD_ROLES = new Set(['Input', 'Real', 'Integer', 'Int64', 'Date', 'DateTime', 'Time', 'ComboBox',
    'CheckBox', 'SegmentedEntry', 'MultilineInput', 'Guid', 'RadioButton', 'QuickFilter', 'StaticText']);
  // Tile and CountTile: a workspace's tiles (a press opens their menu item, a count tile its filtered list)
  const BUTTON_ROLES = new Set(['CommandButton', 'MenuItemButton', 'Button', 'DropDialogButton', 'MenuButton',
    'ToggleButton', 'MenuItem', 'Tile', 'CountTile']);
  // an open menu button flyout ("Save and open" etc.) lives outside the form/dialog it belongs to
  const DROP_BUTTON = '[data-dyn-role=DropDialogButton]';
  const dropPopups = () => Array.from(document.querySelectorAll('[data-dyn-role=DropDialogPopup]')).filter(vis);
  const expandedDropButtons = () => Array.from(document.querySelectorAll(DROP_BUTTON))
    .map(control => control.matches('button') ? control : control.querySelector('button'))
    .filter(button => button?.getAttribute('aria-expanded') === 'true');
  const openMenus = () => Array.from(document.querySelectorAll('.flyoutButton-flyOut[role=menu], [role=menu].sysPopup'))
    .filter(e => vis(e) && e.querySelector('[data-dyn-controlname]'));
  const vis = (e) => {
    if (!e || !e.getBoundingClientRect) return false;
    const r = e.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) return false;
    const s = getComputedStyle(e);
    return s.visibility !== 'hidden' && s.display !== 'none';
  };
  const text = (e) => ((e && (e.innerText || e.textContent)) || '').replace(/\s+/g, ' ').trim();
  const cname = (e) => e.getAttribute('data-dyn-controlname') || '';
  const drole = (e) => e.getAttribute('data-dyn-role') || '';
  const area = (e) => { const r = e.getBoundingClientRect(); return r.width * r.height; };
  const byPos = (x, y) => { const p = x.getBoundingClientRect(), q = y.getBoundingClientRect();
    return Math.abs(p.top - q.top) > 4 ? p.top - q.top : p.left - q.left; };
  const inView = (e) => {
    const g = e.parentElement && e.parentElement.closest(GRID);
    if (!g) return true;
    const r = e.getBoundingClientRect(), b = g.getBoundingClientRect();
    return r.bottom > b.top + 1 && r.top < b.bottom - 1;
  };
  const inputOf = (e) => e.matches('input:not([type=checkbox]):not([type=radio]), textarea, select') ? e
    : e.querySelector('input:not([type=hidden]):not([type=checkbox]):not([type=radio]), textarea, select');
  // a checkbox or a toggle (span.toggle-box[role=switch] drawn over a zero-size span[role=checkbox]):
  // click what is visible, read the state from either
  const CHECK = '[role=checkbox], [role=switch], input[type=checkbox]';
  const checkOf = (e) => {
    if (e.matches(CHECK)) return e;
    const all = Array.from(e.querySelectorAll(CHECK));
    return all.find(vis) || all[0] || null;
  };
  const radios = e => drole(e) === 'RadioButton' ? Array.from(e.querySelectorAll('input[type=radio]'))
    .filter(r => r.closest('[data-dyn-role=RadioButton]') === e) : [];
  const radioLabel = r => (r.labels?.[0]?.textContent || r.getAttribute('aria-label') || '').trim();
  const isCheck = (e) => drole(e) === 'CheckBox' || (!!checkOf(e) && !inputOf(e));
  const checked = (e) => { const all = e.matches(CHECK) ? [e] : Array.from(e.querySelectorAll(CHECK));
    return all.some(c => c.getAttribute('aria-checked') === 'true' || c.checked === true); };
  const checkState = (e) => {
    if (e.matches('input[type=checkbox]')) return e.indeterminate ? null : e.checked;
    const value = e.getAttribute('aria-checked');
    return value === 'true' ? true : value === 'false' ? false : null;
  };
  const firstLine = (e) => ((e && (e.innerText || e.textContent)) || '').split('\n').map(x => x.trim()).filter(Boolean)[0] || '';
  // A tab contains content as well as its header. Never borrow a nested tab's header or
  // a link/button from the content; an unknown or ambiguous header must not dispatch a click.
  const tabHeader = (e) => {
    if (e.matches('button, [role=tab]')) return vis(e) ? e : null;
    if (drole(e) === 'PivotItem') {
      // Pivot headers sit beside their panels. D365 can omit aria-controls, in which
      // case the panel's aria-labelledby and the header's control name identify the pair.
      const ids = (e.getAttribute('aria-labelledby') || '').trim().split(/\s+/).filter(Boolean);
      const owner = '[data-dyn-role=Form], [data-dyn-role=Popup], [role=dialog], [role=alertdialog]';
      const parent = e.closest(owner);
      const headers = ids.map(id => document.getElementById(id)).filter(h => {
        if (!h || !h.matches('[role=tab]') || !vis(h) || !e.id || !parent || h.closest(owner) !== parent) return false;
        const controls = h.getAttribute('aria-controls');
        return controls === e.id || (controls === null && cname(h) === cname(e) + '_header');
      });
      return headers.length === 1 ? headers[0] : null;
    }
    const headers = Array.from(e.querySelectorAll('.appBarTab-header, .section-page-caption, [role=tab]'))
      .filter(h => h.closest(TAB) === e && vis(h));
    if (headers.length) return headers.length === 1 ? headers[0] : null;
    const direct = Array.from(e.children)
      .filter(h => h.matches('button[aria-expanded], [data-dyn-role=TabPageHeader], [data-dyn-role=SectionPageHeader]'))
      .map(h => h.matches('button') ? h : (h.querySelector('button, [role=tab]') || h)).filter(vis);
    return direct.length === 1 ? direct[0] : null;
  };
  const controlVisible = (e) => vis(e) || (drole(e) === 'PivotItem' && !!tabHeader(e));
  const labelOf = (e) => {
    const role = drole(e);
    if (TAB_ROLES.has(role)) return e.getAttribute('aria-label') || firstLine(tabHeader(e));
    const l = e.querySelector('label');
    const i = inputOf(e);
    return (l && text(l)) || e.getAttribute('aria-label') || (i && i.getAttribute('aria-label')) ||
      e.getAttribute('title') || (BUTTON_ROLES.has(drole(e)) || drole(e) === 'AppBarTab' ? text(e) : '') || '';
  };
  const secretName = new RegExp(secretNamePattern, 'i');
  const secretControl = (e) => {
    const i = inputOf(e);
    return !!(i && i.type === 'password') || secretName.test(cname(e));
  };
  const valueOf = (e) => {
    if (secretControl(e)) return '***';
    if (drole(e) === 'RadioButton') {
      const current = radios(e).find(r => r.checked);
      return current ? radioLabel(current) : '';
    }
    if (isCheck(e)) return checked(e) ? 'Yes' : 'No';
    const i = inputOf(e);
    return i ? (i.value || '') : text(e);
  };
  const readOnly = (e) => {
    if (drole(e) === 'RadioButton') return !radios(e).some(r => !r.matches(':disabled')) || e.getAttribute('aria-disabled') === 'true';
    if (isCheck(e)) { const c = checkOf(e); return !!c && (c.getAttribute('aria-readonly') === 'true' || c.disabled === true || c.getAttribute('aria-disabled') === 'true'); }
    const i = inputOf(e);
    return !i || i.readOnly || i.disabled || i.getAttribute('aria-readonly') === 'true';
  };
  const enabled = (e) => {
    const b = TAB_ROLES.has(drole(e)) ? tabHeader(e) : (e.matches('button') ? e : (e.querySelector('button') || e));
    return !!b && !(b.disabled || e.getAttribute('aria-disabled') === 'true' || b.getAttribute('aria-disabled') === 'true' ||
      e.classList.contains('disabled'));
  };
  const isLink = (c) => !!c.querySelector('a, [role=link], [class*=yperlink]');
  // D365's file upload control (DocumentUpload: the attachments' "Upload document" with its Browse button
  // over an input[type=file]; FileUpload on other forms): it opens the operating system's file picker
  const UPLOAD = '[data-dyn-role=DocumentUpload], [data-dyn-role=FileUpload]';
  const uploadOf = (e) => { const u = e.closest(UPLOAD); return u ? (cname(u) || drole(u)) : ''; };

  function exposedMessageDialog(dialog) {
    if (formName(dialog) !== 'SysBoxForm' || dialog.closest('[aria-hidden=true]')) return false;
    const buttons = Array.from(dialog.querySelectorAll('button, [role=button], input[type=button]')).filter(vis);
    // Compare the browser's hit result when a popup remains mounted behind the question.
    return (buttons.length ? buttons : [dialog.querySelector(MESSAGE_BOX) || dialog]).some(target => {
      const rect = target.getBoundingClientRect();
      const hit = document.elementFromPoint((rect.left + rect.right) / 2, (rect.top + rect.bottom) / 2);
      return hit && target.contains(hit);
    });
  }

  function scope(ignore = null) {
    const pops = Array.from(document.querySelectorAll('[data-dyn-role=Popup]')).filter(e => e !== ignore && vis(e));
    // a hover preview of a linked record (form *_AutoEnhancedPreview_*, or a preview form such as
    // InventTablePreview over a sales line's item) is not a dialog to work in
    const dialogs = Array.from(document.querySelectorAll(DIALOG))
      .filter(d => d !== ignore && vis(d) && !/EnhancedPreview|Preview$|PreviewPart$/i.test(formName(d)));
    if (pops.length) {
      const dialog = dialogs.reverse().find(exposedMessageDialog);
      if (dialog) return {el: dialog, kind: 'dialog'};
      const el = pops[pops.length - 1];
      return {el, kind: el.classList.contains('lookup-popup') ? 'lookup' : 'popup'};
    }
    if (dialogs.length) return {el: dialogs[dialogs.length - 1], kind: 'dialog'};
    const forms = Array.from(document.querySelectorAll('[data-dyn-role=Form]')).filter(vis);
    if (forms.length) return {el: forms.reduce((x, y) => area(y) > area(x) ? y : x), kind: 'form'};
    return {el: document.body, kind: 'page'};
  }
  const formName = (el) => el.getAttribute('data-dyn-form-name') || el.getAttribute('data-dyn-formname') ||
    ((el.querySelector('[data-dyn-form-name]') || {getAttribute: () => ''}).getAttribute('data-dyn-form-name')) || '';

  const MESSAGE_BOX = '[data-dyn-role=MessageBox]';
  const ERROR_SYMBOL = '.Error-symbol';

  function messageBox(sc, icons = ERROR_SYMBOL) {
    if (sc.kind !== 'dialog' || formName(sc.el) !== 'SysBoxForm') return null;
    const box = Array.from(sc.el.querySelectorAll(MESSAGE_BOX)).find(e =>
      vis(e) && Array.from(e.querySelectorAll(icons)).some(vis));
    return box || null;
  }

  function markErrorBoxes() {
    // A close/acknowledgement must not report the error it is dismissing. Remember visible
    // boxes even if another dialog covers them. A full navigation gets a fresh document.
    document.__pondntPriorErrorBoxes = new WeakSet(Array.from(document.querySelectorAll(DIALOG))
      .filter(vis).map(el => messageBox({kind: 'dialog', el})).filter(Boolean));
  }

  function foregroundError() {
    if (!document.querySelector(MESSAGE_BOX + ' ' + ERROR_SYMBOL)) return null;
    const sc = scope();
    const box = messageBox(sc);
    if (!box || document.__pondntPriorErrorBoxes?.has(box) || box.closest('[aria-hidden=true]')) return null;
    const rect = box.getBoundingClientRect();
    const hit = document.elementFromPoint((rect.left + rect.right) / 2, (rect.top + rect.bottom) / 2);
    if (!sc.el.contains(hit)) return null;

    // innerText omits collapsed details and preserves the line breaks between visible messages.
    const lines = box.innerText.split('\n').map(line => line.trim()).filter(Boolean);
    const secrets = Array.from(box.querySelectorAll('[data-dyn-controlname], input[type=password]'))
      .filter(e => vis(e) && secretControl(e))
      .flatMap(e => (e.innerText || '').split('\n').map(line => line.trim()).filter(Boolean));
    const message = lines.map(line => secrets.reduce((safe, secret) => safe.replaceAll(secret, '***'), line))
      .join('\n').slice(0, 8000);
    return {dialog_form: formName(sc.el), buttons: controls(sc.el, false, false).buttons, message};
  }

  // D365 moves an unpinned tab's content under BODY. Its flyout retains the tab's ID plus
  // "_flyout"; only an expanded tab inside this scope may contribute that detached root.
  function scopeRoots(root) {
    const roots = [root];
    for (const tab of root.querySelectorAll('[data-dyn-role=AppBarTab]')) {
      const head = tabHeader(tab);
      if (!tab.id || !vis(tab) || !head || head.getAttribute('aria-expanded') !== 'true') continue;
      const flyout = document.getElementById(tab.id + '_flyout');
      if (flyout && flyout.classList.contains('appBar-flyout') && vis(flyout) &&
          flyout.getAttribute('aria-hidden') !== 'true' && !root.contains(flyout)) roots.push(flyout);
    }
    return roots;
  }
  const queryScope = (root, selector) => Array.from(new Set(scopeRoots(root)
    .flatMap(r => Array.from(r.querySelectorAll(selector)))));

  function messageEntries() {
    const out = [];
    for (const s of document.querySelectorAll('[data-dyn-role=MessageBarSection]')) {
      if (!vis(s)) continue;
      const m = /messageBarSection-(\w+)/.exec(s.className.toString());
      const severity = m ? m[1].toLowerCase() : 'info';
      const region = s.querySelector('.messageBar-messageRegion') || s;
      const items = Array.from(region.querySelectorAll('li')).filter(e => text(e));
      for (const node of items.length ? items : [region]) {
        const content = text(node);
        if (content) out.push({node, severity, text: content.slice(0, 8000)});
      }
    }
    return out;
  }

  function messages() {
    const seen = new Set();
    return messageEntries().flatMap(({severity, text}) => {
      const key = severity + text;
      if (seen.has(key)) return [];
      seen.add(key);
      return [{severity, text}];
    });
  }

  function actionCenterMessages() {
    const messaging = window.$dyn?.messaging;
    const types = messaging?.MessageType;
    const groups = peekOf(messaging?.MessageCenterManager?.messages);
    if (!types || !Array.isArray(groups)) return [];
    const severity = new Map(Object.entries(types).flatMap(([key, value]) => {
      const kind = key.toLowerCase();
      return ['error', 'warning', 'info', 'information'].includes(kind)
        ? [[value, kind === 'information' ? 'info' : kind]] : [];
    }));
    const out = [], seen = new Set();
    const visit = (item, depth) => {
      if (!item || seen.has(item) || depth > 24 || out.length >= 1000) return;
      seen.add(item);
      const section = peekOf(item.prefixSection);
      if (section) {
        visit(section, depth + 1);
        return;
      }
      for (const key of ['messages', 'sections']) {
        const members = peekOf(item[key]);
        if (Array.isArray(members)) for (const member of members) visit(member, depth + 1);
      }
      const id = peekOf(item.messageId), value = peekOf(item.text);
      const kind = severity.get(peekOf(item.type));
      if (peekOf(item.isMessage) === true && (typeof id === 'number' || typeof id === 'string')
          && kind && typeof value === 'string' && value.trim()) {
        out.push({id: String(id), severity: kind, text: value.trim().slice(0, 8000)});
      }
    };
    for (const group of groups) visit(group, 0);
    return out;
  }

  const SET_WATCH = Symbol.for('boring-pondnt.set-watch');

  function setWatch(phase, name, nth, explicit) {
    const sc = scope();
    const previous = document[SET_WATCH];
    if (previous) {
      previous.mark(previous.observer.takeRecords());
      previous.observer.disconnect();
    }
    delete document[SET_WATCH];
    if (phase === 'start') {
      const at = locate(name, nth, 'field', explicit, sc, false);
      if (!at.field || secretControl(at.field)) return false;
      const binding = at.row && at.grid && modelRowIdentity(gridModel(at.grid), at.row, true);
      if (at.row && !binding) return false;
      const before = new Map(messageEntries().map(m => [m.node, m.severity + m.text]));
      const centerBefore = new Set(actionCenterMessages().map(m => m.id));
      const changed = new Set();
      const mark = records => {
        for (const r of records) {
          if (r.type === 'characterData' || r.addedNodes.length || r.removedNodes.length) changed.add(r.target);
        }
      };
      const observer = new MutationObserver(mark);
      observer.observe(document.body, {subtree: true, childList: true, characterData: true});
      const valid = inputOf(at.field)?.getAttribute('aria-invalid') === 'false';
      document[SET_WATCH] = {sc, name, nth, explicit, at, binding, before, centerBefore, changed, observer, mark, valid};
      return true;
    }
    if (!previous) return null;
    const {sc: origin, at, binding, before, centerBefore, changed} = previous;
    const current = origin.el.isConnected ? locate(previous.name, previous.nth, 'field', previous.explicit, origin, false) : {};
    let field = null, fieldInvalid = false;
    if (current.field && cname(current.field) === cname(at.field) && !secretControl(current.field)) {
      const now = binding && current.grid === at.grid && modelRowIdentity(gridModel(current.grid), current.row, true);
      if (!binding || (now && binding.tracking === now.tracking && binding.recid === now.recid)) {
        field = {control: cname(current.field), scope: origin.kind, form: formName(origin.el), value: valueOf(current.field)};
        fieldInvalid = inputOf(current.field)?.getAttribute('aria-invalid') === 'true';
        if (previous.valid && fieldInvalid) field.invalid = true;
      }
    }
    const entries = messageEntries().filter(m => m.severity === 'warning' || m.severity === 'error');
    const redraws = entries.filter(m => before.get(m.node) !== m.severity + m.text
      || Array.from(changed).some(n => m.node.contains(n)));
    // A fresh Action center ID can reissue the warning without a change to the message bar node.
    const reissued = entries.length ? actionCenterMessages().filter(m => !centerBefore.has(m.id) &&
      entries.some(n => n.severity === m.severity && n.text === m.text))
      .map(({severity, text}) => ({severity, text})) : [];
    const notices = Array.from(new Map([...redraws, ...reissued].map(({severity, text}) =>
      [severity + text, {severity, text}])).values());
    let dialog = null;
    if (sc.el !== origin.el) {
      const box = messageBox(sc, '.Error-symbol,.Warning-symbol');
      const icon = Array.from(box?.querySelectorAll('.Error-symbol,.Warning-symbol') || []).find(vis);
      if (icon && text(box)) dialog = {scope: sc.kind, form: formName(sc.el),
        message: {severity: icon.classList.contains('Error-symbol') ? 'error' : 'warning', text: text(box).slice(0, 8000)}};
    }
    return {field, field_invalid: fieldInvalid, messages: notices, reissued, dialog};
  }

  const MESSAGE_DETAILS_PANE = '[data-dyn-role=Dialog].prefixMessageSection[role=dialog]';
  const ACTION_CENTER = '.messageCenter[role=dialog]';
  const ACTION_CENTER_BUTTON = 'navBarMessageCenter';
  const messageVisible = e => vis(e) && !e.closest('[aria-hidden=true], [hidden]');
  const PANE_HIDE = '[data-dyn-controlname="$Dialog-HideButton"]';

  function actionCenterTrigger(sc) {
    if (!(sc.kind === 'form' || sc.kind === 'page' || sc.el.matches(ACTION_CENTER)) || openMenus().length) return null;
    const buttons = Array.from(document.querySelectorAll(
      '#dynNavigationBarMessages[data-dyn-role=MessageCenterButton] button[data-dyn-controlname="navBarMessageCenter"]'))
      .filter(e => messageVisible(e) && enabled(e));
    return buttons.length === 1 ? buttons[0] : null;
  }

  function messagePoint(link, target) {
    link.scrollIntoView({block: 'nearest', inline: 'nearest'});
    const r = link.getBoundingClientRect(), x = r.left + r.width / 2, y = r.top + r.height / 2;
    Object.assign(target, {x, y});
    if (!link.contains(document.elementFromPoint(x, y))) target.covered = {by: 'overlapping control'};
    return target;
  }

  function messageDetailTarget(sc, link, message) {
    const target = {control: 'MessageDetails', role: 'MessageDetailsLink', scope: sc.kind,
      message_id: message.messageId, form_id: sc.el.id, center_open: sc.el.matches(ACTION_CENTER)};
    const menus = openMenus();
    if (!menus.length) return messagePoint(link, target);
    const [menu] = menus;
    const focus = document.activeElement?.closest('[data-dyn-role=MenuItem]');
    if (menus.length === 1 && menu.id && menu.matches('.flyoutButton-flyOut.sysPopup') && focus && menu.contains(focus)) {
      const triggers = queryScope(sc.el, '[data-dyn-role=MenuButton] button[aria-controls][aria-expanded=true]')
        .filter(button => messageVisible(button) && button.getAttribute('aria-controls') === menu.id);
      if (triggers.length === 1 && triggers[0].id) {
        target.message_menu = {id: menu.id, trigger: triggers[0].id};
        return target;
      }
    }
    target.covered = {by: 'an open action menu'};
    return target;
  }

  function messageDetailLinks(sc) {
    const prefix = window.$dyn?.messaging?.PrefixRootMessage;
    if (!prefix || !window.$dyn?.context || !['form', 'dialog', 'popup'].includes(sc.kind)) return [];
    const selector = sc.el.matches(ACTION_CENTER) ? '.messageCenter-list .messageCenter-itemLink[role=link]'
      : '[data-dyn-role=MessageBarSection] .messageBar-detailLink[role=link]';
    return Array.from(sc.el.querySelectorAll(selector))
      .filter(e => messageVisible(e) && enabled(e))
      .flatMap(link => {
        const message = $dyn.context(link);
        return message instanceof prefix ? [{link, message}] : [];
      });
  }

  function messageDetails(root) {
    if (!root.matches(MESSAGE_DETAILS_PANE) || !messageVisible(root)) return null;
    const titleId = root.getAttribute('aria-labelledby');
    const header = titleId && document.getElementById(titleId);
    const elements = Array.from(root.querySelectorAll('.prefixMessage-messageText')).filter(messageVisible);
    const details = {title: header ? text(header).slice(0, 200) : '',
      messages: elements.slice(0, 100).map(e => ({
        severity: (e.getAttribute('aria-label') || '').slice(0, 60),
        text: text(e).slice(0, 2000)
      }))};
    if (elements.length > 100) details.truncated = true;
    return details;
  }

  function gridRows(g) {
    const rows = Array.from(g.querySelectorAll('[role=row]'));
    let header = null; const body = [];
    for (const r of rows) {
      const isHeader = !!r.querySelector('[role=columnheader]') || (!header && !body.length && !r.querySelector('input'));
      if (isHeader) { if (!header) header = r; continue; }
      if (vis(r) && inView(r)) body.push(r);
    }
    body.sort(byPos);
    return {header, body};
  }
  function cellsOf(r) {
    return Array.from(r.querySelectorAll('[role=gridcell], [role=columnheader]')).filter(vis);
  }
  function cellName(c) { const n = c.matches('[data-dyn-controlname]') ? c : c.querySelector('[data-dyn-controlname]'); return n ? cname(n) : ''; }
  function cellValue(c) { const n = c.querySelector('[data-dyn-controlname]') || c; return valueOf(n); }
  const rowKey = r => r.getAttribute('aria-rowindex') || r.getAttribute('data-dyn-row') || '';

  function readGrid(g, maxRows) {
    const {header, body} = gridRows(g);
    let columns = header ? cellsOf(header).map(c => ({name: cellName(c), label: text(c)})) : [];
    if (!columns.length && body.length) columns = cellsOf(body[0]).map(c => ({name: cellName(c), label: ''}));
    const keep = columns.map(c => !!(c.name || c.label));
    const rows = body.slice(0, maxRows).map((r, i) => {
      const cells = cellsOf(r);
      const values = columns.map((col, k) => {
        const c = cells.find(x => col.name && cellName(x) === col.name) || (cells.length === columns.length ? cells[k] : null);
        return c ? cellValue(c) : '';
      }).filter((v, k) => keep[k]);
      const row = {row: i, values};
      const key = rowKey(r);
      if (key) row.key = key;
      if (r.getAttribute('aria-selected') === 'true' || /selected|activeRow/i.test(r.className.toString())) row.selected = true;
      return row;
    });
    const total = g.getAttribute('aria-rowcount') || (g.querySelector('[aria-rowcount]') || {getAttribute: () => null}).getAttribute('aria-rowcount');
    const out = {name: cname(g), columns: columns.filter((c, k) => keep[k]), rows, visible_rows: body.length};
    if (total) out.rowcount_hint = Number(total);
    return out;
  }
  // D365 grids render only the rows near the visible area: scrolling their container (like a person)
  // brings the next rows into the DOM. The scroller is the grid's tallest scrollable descendant.
  function scrollerOf(g) {
    let best = null;
    for (const e of [g, ...g.querySelectorAll('*')]) {
      if (e.scrollHeight <= e.clientHeight + 4) continue;
      const oy = getComputedStyle(e).overflowY;
      if ((oy === 'auto' || oy === 'scroll') && (!best || e.clientHeight > best.clientHeight)) best = e;
    }
    return best;
  }
  function findGrid(root, name) {
    const grids = queryScope(root, GRID).filter(vis);
    return name ? grids.find(g => cname(g) === name) : grids.sort((x, y) => area(y) - area(x))[0];
  }

  // Tree controls (data-dyn-role=Tree): li[role=treeitem] nodes with aria-level/-expanded/-selected and
  // D365's node id (data-dyn-id); the label is the node header's label span (aria-label may carry a
  // checkbox state such as "mixed"). Children of a collapsed node are not rendered.
  const TREE = '[data-dyn-role=Tree]';
  const treeHead = li => li.querySelector(':scope > .treeView-treeItem-header') || li;
  const treePart = (li, selector) => Array.from(treeHead(li).querySelectorAll(selector))
    .find(element => element.closest('li[role=treeitem]') === li);
  const nodeLabel = li => {
    const label = treePart(li, '.treeView-treeItemLabel');
    return label ? text(label) : (li.getAttribute('aria-label') || '');
  };
  const treeCheckbox = li => treePart(li, '.treeView-checkbox, input[type=checkbox], [role=checkbox]');
  function treeCheckState(li, checkbox = treeCheckbox(li)) {
    const value = checkbox?.getAttribute('aria-checked') ?? li.getAttribute('aria-checked');
    if (value === 'mixed' || checkbox?.indeterminate === true) return 'mixed';
    if (value === 'true') return 'checked';
    if (value === 'false') return 'unchecked';
    const input = checkbox?.matches('input[type=checkbox]') ? checkbox : checkbox?.querySelector('input[type=checkbox]');
    if (input) return input.indeterminate ? 'mixed' : input.checked ? 'checked' : 'unchecked';
    return checkbox || value !== null ? 'unavailable' : null;
  }
  const treeNodes = t => Array.from(t.querySelectorAll('li[role=treeitem]')).filter(li => li.closest(TREE) === t && vis(li));

  function readTree(t, max) {
    const nodes = [];
    for (const li of treeNodes(t).slice(0, max)) {
      const node = {label: nodeLabel(li), level: Number(li.getAttribute('aria-level')) || 1};
      const expanded = li.getAttribute('aria-expanded'), checked = treeCheckState(li);
      if (expanded !== null) node.expanded = expanded === 'true';
      if (li.getAttribute('aria-selected') === 'true') node.selected = true;
      if (checked !== null) node.check_state = checked;
      nodes.push(node);
    }
    return {name: cname(t), nodes};
  }

  function treePoint(out, prefix, target, label = false) {
    if (!vis(target) || target.closest('[disabled], [aria-disabled=true]')) return;
    const box = target.getBoundingClientRect();
    const x = box.left + (label ? Math.min(box.width / 2, 30) : box.width / 2);
    const y = box.top + box.height / 2;
    const hit = document.elementFromPoint(x, y);
    if (!hit || !target.contains(hit)) return;
    out[prefix + 'x'] = x;
    out[prefix + 'y'] = y;
  }

  function treeNode(name, parent, label) {
    const sc = scope();
    const visible = queryScope(sc.el, TREE).filter(vis);
    const trees = name ? visible.filter(t => cname(t) === name) : visible;
    if (trees.length !== 1) return {error: trees.length ? 'ambiguous' : 'not_found',
      what: 'tree', scope: sc.kind, trees: visible.map(cname)};
    const t = trees[0], nodes = treeNodes(t);
    const parents = parent === null ? [] : nodes.filter(li => li.getAttribute('data-dyn-id') === String(parent));
    if (parent !== null && parents.length !== 1) return {error: parents.length ? 'ambiguous' : 'not_found',
      what: 'node', tree: cname(t)};
    const kids = nodes.filter(li => {
      const up = li.parentElement?.closest('li[role=treeitem]');
      return parent !== null ? up === parents[0] : !up || !t.contains(up);
    });
    const want = String(label).trim().toLowerCase();
    const hits = kids.filter(li => nodeLabel(li).trim().toLowerCase() === want);
    if (hits.length !== 1) return {error: hits.length ? 'ambiguous' : 'not_found', what: 'node', tree: cname(t),
      options: kids.map(nodeLabel).slice(0, 60)};
    const li = hits[0];
    const lab = treePart(li, '.treeView-treeItemLabel') || treeHead(li);
    const checkbox = treeCheckbox(li), expanded = li.getAttribute('aria-expanded');
    lab.scrollIntoView({block: 'nearest', inline: 'nearest'});
    const node = {tree: cname(t), tree_id: t.id, form_id: sc.el?.id || '', form: formName(sc.el), scope: sc.kind,
      id: li.getAttribute('data-dyn-id') || '', label: nodeLabel(li),
      expanded: expanded === null ? null : expanded === 'true',
      selected: li.getAttribute('aria-selected') === 'true', check_state: treeCheckState(li, checkbox)};
    treePoint(node, '', lab, true);
    treePoint(node, 'b', treePart(li, '.treeView-treeExpandCollapse'));
    treePoint(node, 'c', checkbox);
    return node;
  }

  const QUERY_GROUP = '[data-dyn-role=Group][data-dyn-controlname^="QG_"]';

  function queryTable(e, query) {
    for (let group = e.parentElement; group && group !== query; group = group.parentElement) {
      const name = drole(group) === 'Group' && /^\d+_([A-Za-z_][A-Za-z0-9_]*)$/.exec(cname(group));
      if (name) return name[1];
    }
    return null;
  }

  function queryField(e) {
    const numeric = /^(\d+)\.\d+\.\d+$/.exec(cname(e));
    if (!FIELD_ROLES.has(drole(e)) || !numeric) return null;
    const query = e.closest(QUERY_GROUP);
    if (!query || !query.closest('[data-dyn-controlname=QueriesGroup]')) return null;
    const label = labelOf(e).trim().slice(0, 80);
    if (!label) return null;
    const section = e.closest('[data-dyn-role=SectionPage]');
    const field = {label};
    if (section && cname(section)) field.section = cname(section);
    let table = queryTable(e, query);
    if (!table) {
      // Ungrouped ranges keep the same numeric table ID as grouped ranges in this query.
      const siblings = query.querySelectorAll('[data-dyn-controlname^="' + numeric[1] + '."]');
      const tables = new Set(Array.from(siblings)
        .filter(s => s.closest(QUERY_GROUP) === query && FIELD_ROLES.has(drole(s)) && /^\d+\.\d+\.\d+$/.test(cname(s)))
        .map(s => queryTable(s, query)).filter(Boolean));
      if (tables.size === 1) [table] = tables;
    }
    if (table) {
      field.table = table;
      field.selector = table + '.' + label;
    }
    return field;
  }

  function namedLinkAction(e) {
    if (TAB_ROLES.has(drole(e)) || FIELD_ROLES.has(drole(e))) return false;
    const selector = 'a, [role=link], .dyn-hyperlink';
    const links = e.matches(selector) ? [e] : Array.from(e.querySelectorAll(selector));
    return links.some(link => link.closest('[data-dyn-controlname]') === e && controlVisible(link));
  }

  function controls(root, full, legacy = false) {
    const fieldsOut = [], buttons = [], actionTabs = [], tabs = [], other = [], queryFields = [];
    const count = {};
    const key = (i) => i.nth ? i.name + '[' + i.nth + ']' : i.name;
    const roots = scopeRoots(root);
    const details = listDetails(root);
    const all = queryScope(root, '[data-dyn-controlname]')
      .filter(e => (controlVisible(e) || details?.panel === e) && inView(e));
    all.sort(byPos);
    for (const e of all) {
      const g = e.parentElement && e.parentElement.closest(GRID);
      if (g && roots.some(r => r.contains(g))) continue;
      const role = drole(e), name = cname(e);
      if (!name) continue;
      const nth = count[name] = (count[name] === undefined ? 0 : count[name] + 1);
      const item = {name};
      if (nth) item.nth = nth;
      const label = labelOf(e).slice(0, 60);
      if (label && label !== name) item.label = label;
      if (FIELD_ROLES.has(role) && (inputOf(e) || isCheck(e) || radios(e).length || role === 'StaticText')) {
        item.value = valueOf(e).slice(0, 200);
        if (readOnly(e)) item.readonly = true;
        if (e.querySelector('.statusMandatory') || e.classList.contains('statusMandatory')) item.required = true;
        if (role !== 'Input') item.role = role;
        if (full && role === 'RadioButton') item.options = radios(e).map(radioLabel);
        fieldsOut.push(item);
        const query = queryField(e);
        if (query) queryFields.push({name: key(item), ...query, ...(item.readonly ? {readonly: true} : {})});
      } else if (BUTTON_ROLES.has(role) || namedLinkAction(e)
                 || (root.matches(MESSAGE_DETAILS_PANE) && e.matches(PANE_HIDE))) {
        if (!enabled(e)) item.disabled = true;
        buttons.push(item);
      } else if (role === 'AppBarTab') {
        actionTabs.push(item);
      } else if (TAB_ROLES.has(role)) {
        const head = tabHeader(e);
        const ex = e.getAttribute('aria-expanded') || (head && head.getAttribute('aria-expanded'));
        if (ex !== null) item.expanded = ex === 'true';
        if (head && head.hasAttribute('aria-selected')) item.selected = head.getAttribute('aria-selected') === 'true';
        if (details?.panel === e) {
          if (details.label && details.label !== name) item.label = details.label;
          item.selected = details.active && vis(e);
        }
        tabs.push(item);
      } else if (full) {
        item.role = role || e.getAttribute('role') || e.tagName.toLowerCase();
        const t = text(e).slice(0, 60); if (t) item.text = t;
        other.push(item);
      }
    }
    if (full && legacy) return {fields: fieldsOut, buttons, action_tabs: actionTabs, tabs, other};
    // The state keeps name[#nth] -> value. Full detail adds control metadata below it.
    // filter-pane operator buttons carry generated numeric names: noise in the compact view
    const named = buttons.filter(b => !/^\d+$/.test(b.name));
    const out = {fields: {}, readonly: {}, buttons: named.filter(b => !b.disabled).map(key),
      disabled: named.filter(b => b.disabled).map(key),
      action_tabs: actionTabs.map(t => t.label && t.label !== t.name ? t.name + ' (' + t.label + ')' : t.name),
      tabs: tabs.map(t => key(t) + (t.label && t.label !== t.name ? ' (' + t.label + ')' : '') + (t.expanded === false ? ' [collapsed]' : ''))};
    for (const f of fieldsOut) (f.readonly ? out.readonly : out.fields)[key(f)] = f.value;
    // labels only where the name does not already say it (Proforma -> Posting), to keep the view small
    const norm = (t) => (t || '').toLowerCase().replace(/[^a-z0-9]/g, '');
    const labels = {};
    for (const i of fieldsOut.concat(named)) {
      if (i.label && !norm(i.name).includes(norm(i.label)) && Object.keys(labels).length < 80) labels[key(i)] = i.label;
    }
    if (Object.keys(labels).length) out.labels = labels;
    const missing = fieldsOut.filter(f => f.required && !f.readonly && !f.value).map(key);
    if (missing.length) out.missing = missing;
    if (queryFields.length) out.query_fields = queryFields;
    if (full) out.controls = {
      fields: fieldsOut.map(({value, ...metadata}) => metadata),
      buttons, action_tabs: actionTabs, tabs, other
    };
    return out;
  }

  function state(full, maxRows, legacy) {
    const sc = scope();
    const out = {scope: sc.kind, form: formName(sc.el), title: document.title.split(' -- ')[0],
      busy: typeof $dyn !== 'undefined' && $dyn.clientBusy ? !!$dyn.clientBusy() : null, messages: messages()};
    const cap = Array.from(sc.el.querySelectorAll('.titleField')).filter(vis)[0];
    if (cap && text(cap)) out.caption = text(cap).slice(0, 200);
    if (sc.kind === 'dialog' || sc.kind === 'popup') out.dialog_text = text(sc.el).slice(0, 400);
    if (messageBox(sc)) {
      out.dialog_severity = 'error';
    }
    Object.assign(out, controls(sc.el, full, legacy));
    const center = sc.el.matches(ACTION_CENTER);
    const trigger = actionCenterTrigger(sc);
    if (trigger) out.action_center = {open: center, button: ACTION_CENTER_BUTTON};
    const actions = messageDetailLinks(sc).map(({link, message}, nth) => ({
      name: 'MessageDetails', nth, label: text(link), summary: String(message.rootPrefix || '').slice(0, 400)
    }));
    if (actions.length) out.message_actions = actions;
    const details = messageDetails(sc.el);
    if (details) out.message_details = details;
    out.grids = queryScope(sc.el, GRID).filter(vis).map(g => readGrid(g, maxRows));
    const uploads = queryScope(sc.el, UPLOAD).filter(vis).map(u => cname(u) || drole(u));
    if (uploads.length) out.uploads = uploads;
    const trees = queryScope(sc.el, TREE).filter(vis).map(t => readTree(t, 200));
    if (trees.length) out.trees = trees;
    const menu = [];
    for (const m of openMenus()) for (const e of m.querySelectorAll('[data-dyn-controlname]')) {
      if (!vis(e)) continue;
      const n = cname(e), l = labelOf(e) || text(e);
      menu.push(l && l !== n ? n + ' (' + l + ')' : n);
    }
    if (menu.length) out.menu = menu;
    const counter = document.querySelector('.messageCenter-counter');
    if (counter && text(counter) && text(counter) !== '0') out.notifications = Number(text(counter)) || text(counter);
    return out;
  }

  function similar(root, name) {
    const want = name.toLowerCase().replace(/[^a-z0-9]/g, '');
    const out = new Set();
    for (const e of queryScope(root, '[data-dyn-controlname]')) {
      if (!vis(e)) continue;
      const n = cname(e), l = labelOf(e);
      const k = (n + ' ' + l).toLowerCase().replace(/[^a-z0-9 ]/g, '');
      if (want && k.replace(/ /g, '').includes(want)) out.add(l && l !== n ? n + ' (' + l + ')' : n);
      if (out.size >= 12) break;
    }
    return Array.from(out);
  }

  function candidates(root, name, kind) {
    const all = queryScope(root, '[data-dyn-controlname]');
    let c = all.filter(e => cname(e) === name);
    const visible = kind === 'field' ? vis : controlVisible;
    let byName = true;
    if (!c.filter(visible).length) {
      byName = false;
      const want = name.trim().toLowerCase();
      c = all.filter(e => labelOf(e).trim().toLowerCase() === want ||
        (kind === 'field' && queryField(e)?.selector?.toLowerCase() === want));
    }
    const hidden = c.length;
    c = c.filter(e => visible(e) && inView(e) && !e.closest('[role=columnheader]'));
    if (kind === 'field') c = c.filter(e => !TAB_ROLES.has(drole(e)) && (inputOf(e) || isCheck(e) || radios(e).length));
    c = c.filter(e => !c.some(o => o !== e && e.contains(o)));
    // web_state numbers a form's fields without the grid cells: a name both on the form and in grid
    // rows means the form's ([n] counts as in web_state); a name only in rows means the rows
    // (by control name only: a label such as Quantity found on a FastTab and in the active line keeps
    // the rows' active-line choice)
    if (byName) {
      const outside = c.filter(e => !e.closest(GRID));
      if (outside.length && outside.length < c.length) c = outside;
    }
    c.sort(byPos);
    return {list: c, hidden: hidden - c.length, byName};
  }

  function locate(name, nth, kind, explicit, sc = scope(), position = true, observe = false) {
    let {list, hidden, byName} = candidates(sc.el, name, kind);
    if (kind === 'field' && !byName && !explicit && list.length > 1) {
      const query = list.flatMap(e => {
        const field = queryField(e);
        return field ? [{name: cname(e), ...field}] : [];
      });
      if (query.length) return {error: 'ambiguous', reason: 'query_field', candidates: query,
        scope: sc.kind, form: formName(sc.el)};
    }
    if (kind !== 'field' && !(sc.kind === 'dialog' && formName(sc.el) === 'SysBoxForm')) {
      // An open menu takes precedence within its form. A system message box owns its own buttons.
      for (const m of openMenus()) {
        const hit = candidates(m, name, kind);
        if (hit.list.length) { list = hit.list; hidden = 0; break; }
      }
    }
    if (kind !== 'field' && name === ACTION_CENTER_BUTTON) {
      const button = !nth && actionCenterTrigger(sc);
      if (!button) return {error: 'not_found', scope: sc.kind, form: formName(sc.el)};
      return messagePoint(button, {control: ACTION_CENTER_BUTTON, role: 'ActionCenterTrigger', scope: sc.kind,
        trigger_id: button.id, form_id: sc.el.id, center_open: sc.el.matches(ACTION_CENTER)});
    }
    const messageAction = name.trim().toLowerCase() === 'messagedetails';
    if (kind !== 'field' && (messageAction || (!list.length && name.trim().toLowerCase() === 'message details'))) {
      const actions = messageDetailLinks(sc);
      const {link, message} = actions[nth] || {};
      if (link) return messageDetailTarget(sc, link, message);
      if (messageAction) return {error: 'not_found', scope: sc.kind, form: formName(sc.el), count: actions.length};
    }
    if (kind !== 'field' && !nth && sc.kind === 'form' && !openMenus().length) {
      const details = listDetails(sc.el);
      if (details && (!list.length || (list.length === 1 && list[0] === details.panel))
          && (name === cname(details.panel) || (details.label && name.trim().toLowerCase() === details.label.toLowerCase()))) {
        return {control: cname(details.panel), role: 'PivotItem', details_target: detailsTarget(sc.el, details)};
      }
    }
    if (!list[nth]) return {error: 'not_found', scope: sc.kind, form: formName(sc.el), count: list.length,
      hidden_matches: hidden, similar: similar(sc.el, name)};
    // A field repeated in grid rows (a sales line's item): without an explicit occurrence ([n], also [0]), the active
    // row's cell -- where a user types after "Add line" -- not the first row's. The grid's viewmodel
    // knows the active row (its aria row number); the row classes do not (_highlighted is zebra striping).
    const activeRow = el => {
      const r = el.closest('[role=row]');
      if (!r) return false;
      const grid = r.closest(GRID);
      const model = grid && gridModel(grid);
      const tracking = modelRowIdentity(model, r, true)?.tracking;
      const active = peekOf(model?.ActiveRowTrackingId);
      if (tracking && active != null && active !== '') return tracking === String(active);
      let n = null;
      // live 10.0.49: the [role=grid] element carries the grid's name but no viewmodel; the grid
      // control's element above it has it (ReactList): the nearest ancestor that knows the active row
      for (let h = r.parentElement; h && n === null; h = h.parentElement) {
        try { const c = window.$dyn && $dyn.context(h); if (c && typeof c.getActiveRowAriaNumber === 'function') n = c.getActiveRowAriaNumber(); } catch (x) { n = null; }
        if (h.matches('[data-dyn-role=Form]')) break;
      }
      return n !== null && n !== undefined && String(n) === r.getAttribute('aria-rowindex');
    };
    // only for choosing the row to work in, never for model actions: the one row D365 marks selected
    const selectedRow = el => { const r = el.closest('[role=row]'); return !!r && r.getAttribute('aria-selected') === 'true'; };
    const editableCell = el => { const i = inputOf(el); return !!i && !readOnly(el); };
    const inRows = list.length > 1 && list.every(el => el.closest('[role=row]'));
    const selected = list.filter(selectedRow);
    const pick = kind === 'field' && !explicit && inRows ?
      (list.find(activeRow) || (selected.length === 1 ? selected[0] : null) || list.find(editableCell)) : null;
    const e = pick || list[nth], tab = kind !== 'field' && TAB_ROLES.has(drole(e));
    const head = tab ? tabHeader(e) : null;
    if (tab && !head) return {error: 'not_found', reason: 'tab_header_unavailable', control: cname(e),
      role: drole(e), scope: sc.kind, form: formName(sc.el)};
    let target = e;
    // a hyperlink (grid cells: input.dyn-hyperlink) reacts only on its text, which starts at the left
    const link = kind === 'field' || tab ? null : (e.matches('.dyn-hyperlink, a') ? e : e.querySelector('.dyn-hyperlink, a'));
    if (kind === 'field') target = isCheck(e) ? (checkOf(e) || e) : (inputOf(e) || e);
    else if (tab) target = head;
    else if (link) target = link;
    else if (!e.matches('button')) target = e.querySelector('button') || e;
    const row = e.closest('[role=row]');
    const grid = e.closest(GRID);
    if (!position) return {field: e, row, grid};
    const gridField = kind === 'field' && row && grid;
    const key = gridField && rowKey(row);
    const model = gridField && gridModel(grid);
    const binding = gridField && modelRowIdentity(model, row, true);
    const point = () => {
      const r = target.getBoundingClientRect();
      const x = link ? r.left + Math.min(14, r.width / 2) : r.left + r.width / 2;
      const y = r.top + r.height / 2;
      return {x, y, hit: document.elementFromPoint(x, y)};
    };
    target.scrollIntoView({block: 'nearest', inline: 'nearest'});
    let {x, y, hit} = point();
    const coveringGrid = hit?.closest(GRID);
    if (binding && coveringGrid && coveringGrid !== grid && sc.el.contains(coveringGrid)) {
      // A sticky header grid can cover a details cell even inside its scrollport.
      // Scrolling may recycle the DOM, so reposition only a bound record.
      target.scrollIntoView({block: 'center', inline: 'nearest'});
      ({x, y, hit} = point());
    }
    if (gridField && (!target.isConnected || e.closest('[role=row]') !== row || e.closest(GRID) !== grid
        || rowKey(row) !== key || (binding && modelRowIdentity(model, row, true)?.tracking !== binding.tracking))) {
      return {error: 'row_changed', control: cname(e), scope: sc.kind, form: formName(sc.el)};
    }
    // D365's React grid presents enum editors without a data-dyn-role or
    // a field viewmodel. They have their own trigger and list markup.
    const nativeCombo = gridField && e.classList.contains('dyn-combobox');
    const role = nativeCombo ? 'ComboBox' : drole(e);
    const out = {x, y, count: list.length, role, control: cname(e), scope: sc.kind};
    if (kind !== 'field' && role === 'PivotItem' && e.closest('[data-dyn-role=VerticalTabs]') && e.id && target.id) {
      out.vertical_pivot = {panel:e.id, header:target.id};
    }
    if (observe) {
      out.form = formName(sc.el);
      out.label = labelOf(e).slice(0, 80);
      if (grid && row) {
        out.grid = cname(grid);
        const index = gridRows(grid).body.indexOf(row);
        if (index >= 0) out.row = index;
      }
    }
    const observedBinding = binding || (observe && row && grid && modelRowIdentity(gridModel(grid), row, true));
    if (observedBinding && (observe || kind === 'field')
        && row.closest(GRID) === grid && cname(grid)) {
      out.row_binding = {scope: sc.kind, form: formName(sc.el), form_id: sc.el.id, grid: cname(grid),
        grid_id: grid.id, ...observedBinding};
    }
    if (gridField && !binding && !isCheck(e)) {
      // Older grids lack tracking IDs. Only unchanged, unique sibling cells in a complete grid
      // can identify the row across an edit. The edited column cannot identify its own record.
      const read = readGrid(grid, Infinity);
      const captured = read.rows.find(r => r.key === key);
      const signature = uniqueRowSignature(grid, read, captured, cname(e));
      if (signature) out.row_binding = {form_id: sc.el.id, grid_id: grid.id, grid: cname(grid), signature};
    }
    if (role === 'RadioButton') out.radio_id = e.id;
    if (nativeCombo) {
      out.grid_combo = {id: e.id, form_id: sc.el.id, grid_id: grid.id,
        tracking: binding?.tracking, control: cname(e)};
    }
    // D365 applies a viewmodel command to the grid's current record.
    if (row && (grid || e.closest('[role=grid]'))) { out.in_row = true; out.active_row = activeRow(e); }
    // what a click at (x, y) would really hit: a teaching tip or other popup can lie over the control
    const onTarget = hit && (tab ? target.contains(hit) :
      (e.contains(hit) || target.contains(hit) || (!gridField && hit.contains(target))));
    if (!onTarget && (hit || gridField)) {
      const tip = hit?.closest('.qtip');
      const hoverTip = hit?.closest('.qtip.fieldToolTipBase[role=tooltip]');
      const owner = hit?.closest('[data-dyn-controlname]');
      out.covered = {by: (owner && cname(owner)) || String(hit?.className || '').slice(0, 60) || hit?.tagName || 'viewport',
        tip: tip ? tip.id : '', text: firstLine(tip || hit).slice(0, 80)};
      if (hoverTip && !hoverTip.querySelector('a,button,input,select,textarea,[role=button],[tabindex]:not([tabindex="-1"])')) {
        out.covered.hover_tip = true;
      }
    }
    if (cname(e) === 'SystemDefinedCloseButton' && target.contains(hit)) out.close_owner = sc.el.id;
    if (drole(e) === 'DropDialogButton' && target.id && target.contains(hit)) {
      out.drop_trigger = target.id;
      out.drop_expanded = target.getAttribute('aria-expanded');
      out.drop_before = {popups: dropPopups().map(p => p.id), expanded: expandedDropButtons().map(b => b.id)};
    }
    const upload = uploadOf(e);
    if (upload) out.upload = upload;
    if (kind === 'field') {
      // a reference group by its own name: its parts are the fields to set (a click on the group can
      // land on its record hyperlink and open the referenced record)
      if (drole(e) === 'ReferenceGroup') out.parts = Array.from(new Set(Array.from(e.querySelectorAll('[data-dyn-controlname]'))
        .filter(k => vis(k) && inputOf(k) && !k.querySelector('[data-dyn-controlname]')).map(cname)));
      out.check = isCheck(e); out.value = valueOf(e); out.readonly = readOnly(e);
      if (out.check && out.in_row) {
        out.check_state = checkState(target);
        out.check_focused = !!(hit && target.contains(hit) && target.contains(document.activeElement));

      }
      if (secretControl(e)) out.password = true;
    }
    else out.enabled = enabled(e);
    return out;
  }

  function gridCombo(bound, value) {
    const sc = scope();
    const e = bound.id && document.getElementById(bound.id);
    const grid = e?.closest(GRID);
    const row = e?.closest('[role=row]');
    const model = grid && gridModel(grid);
    const identity = model && row && modelRowIdentity(model, row, true);
    if (!e || !bound.form_id || !bound.grid_id || !bound.tracking || sc.el.id !== bound.form_id
        || !sc.el.contains(e) || cname(e) !== bound.control || grid?.id !== bound.grid_id
        || identity?.tracking !== bound.tracking || String(peekOf(model.ActiveRowTrackingId)) !== bound.tracking
        || !e.classList.contains('dyn-combobox') || readOnly(e)) return {error: 'editor_changed'};

    const input = e.querySelector('input[role=combobox]');
    if (!input) return {error: 'editor_changed'};
    const listId = input.getAttribute('aria-controls');
    const popup = listId && document.getElementById(listId);
    const open = input.getAttribute('aria-expanded') === 'true' && popup?.matches('.dyn-combobox-list') && vis(popup);
    const focused = document.activeElement === input;
    const point = target => {
      const r = target.getBoundingClientRect(), x = r.left + r.width / 2, y = r.top + r.height / 2;
      return target.contains(document.elementFromPoint(x, y)) ? {x, y} : {error: 'covered'};
    };
    if (value === null) {
      if (open) return {open: true, focused: focused || popup.contains(document.activeElement)};
      const trigger = e.querySelector('.dyn-combobox-button[role=button]');
      return trigger && vis(trigger) ? point(trigger) : {error: 'trigger_unavailable'};
    }
    if (!open) return {error: 'list_unavailable'};
    const options = [...popup.querySelectorAll('li.dyn-combobox-listitem')].filter(vis);
    const names = options.map(text);
    const hits = options.filter((_, i) => names[i].toLowerCase() === value.trim().toLowerCase());
    if (hits.length !== 1) return {error: hits.length ? 'ambiguous' : 'not_found', options: names};
    const picked = hits[0];
    const highlighted = input.getAttribute('aria-activedescendant');
    if (focused && (highlighted || options.every(option => option.id)
        && new Set(options.map(option => option.id)).size === options.length)) {
      const active = highlighted ? options.findIndex(option => option.id === highlighted) : -1;
      if (highlighted && active === -1) return {error: 'list_position_pending', options: names};
      // An empty editor can open without a highlight. Let the keyboard establish
      // one; coordinates can change when D365 scrolls the list on pointer move.
      return {target: options.indexOf(picked), active, options: names};
    }
    const rect = popup.getBoundingClientRect();
    // React renders the flyout offscreen before positioning it at the editor.
    if (rect.right <= 0 || rect.bottom <= 0 || rect.left >= innerWidth || rect.top >= innerHeight) {
      return {error: 'list_position_pending', options: names};
    }
    let location = point(picked);
    if (location.error) {
      picked.scrollIntoView({block: 'nearest'});
      location = point(picked);
    }
    return {...location, options: names, label: text(picked)};
  }

  // Retain the actual document nodes so a replacement reusing a generated ID
  // cannot inherit ownership. The first disappearance ends this opening.
  const LOOKUP_OWNER = Symbol.for('boring-pondnt.lookup-owner');
  function forgetLookup() {
    document[LOOKUP_OWNER]?.observer?.disconnect();
    delete document[LOOKUP_OWNER];
  }

  function lookupOwner(phase, detail) {
    const sc = scope();
    const pickOwner = Symbol.for('boring-pondnt.lookup-pick-owner');
    if (phase === 'returned') {
      const expected = document[pickOwner];
      delete document[pickOwner];
      return !!expected && sc.el === expected.owner.el && location.href === expected.url &&
        sameLookupField(expected.source, boundLookupField(detail.name, detail.nth, detail.explicit, sc));
    }
    if (phase === 'begin') {
      delete document[pickOwner];
      if (sc.kind === 'lookup') return false;
      forgetLookup();
      if (sc.kind !== 'form' && sc.kind !== 'dialog') return false;
      const source = boundLookupField(detail.name, detail.nth, detail.explicit, sc);
      if (!source) return false;
      document[LOOKUP_OWNER] = {owner: sc, source, url: location.href};
      if (detail.picking) document[pickOwner] = document[LOOKUP_OWNER];
      return true;
    }
    const tracked = document[LOOKUP_OWNER];
    if (phase === 'owns') {
      if (!tracked || !tracked.popup || sc.el !== tracked.popup || tracked.url !== location.href
          || scope(sc.el).el !== tracked.owner.el) return false;
      const current = boundLookupField(detail.name, detail.nth, detail.explicit, tracked.owner);
      if (!sameLookupField(tracked.source, current)) return false;
      if (detail.picking) document[pickOwner] = tracked;
      return true;
    }
    if (phase === 'bind-activity') {
      if (tracked && !tracked.popup && tracked.owner.el === sc.el && tracked.url === location.href) {
        tracked.activity = detail;
      }
      return null;
    }
    if (phase === 'activity') {
      const known = tracked?.activity;
      return known && sc.kind === 'lookup' && sc.el === tracked.popup && tracked.url === location.href
        && known.name === detail.name && known.nth === detail.nth && known.explicit === detail.explicit
        ? known.owner : null;
    }
    if (!tracked || phase !== 'opened' || tracked.popup || sc.kind !== 'lookup'
        || tracked.url !== location.href || scope(sc.el).el !== tracked.owner.el) {
      forgetLookup();
      return false;
    }
    const popup = tracked.popup = sc.el;
    tracked.observer = new MutationObserver(records => {
      if (document[LOOKUP_OWNER] !== tracked) return;
      const removed = records.some(r => Array.from(r.removedNodes).some(node => node.contains(popup)));
      const popupChanged = records.some(r => r.type === 'attributes');
      if (removed || !popup.isConnected
          || (popupChanged && (!vis(popup) || popup.closest('[aria-hidden=true], [hidden]')))) forgetLookup();
    });
    tracked.observer.observe(document.body, {childList: true, subtree: true});
    tracked.observer.observe(popup, {attributes: true, attributeFilter: ['class', 'style', 'hidden', 'aria-hidden']});
    return true;
  }

  function boundLookupField(name, nth, explicit, owner) {
    const {field, row, grid} = locate(name, nth, 'field', explicit, owner, false);
    if (!field || readOnly(field) || uploadOf(field) || drole(field) === 'ReferenceGroup') return null;
    const identity = row && grid ? modelRowIdentity(gridModel(grid), row, true) : null;
    if (row && (!identity || !grid?.id)) return null;
    return {field, grid, identity};
  }

  function lookupResume(restored, name, nth, explicit) {
    const tracked = document[LOOKUP_OWNER];
    if (!tracked?.popup) return null;
    const sc = scope(), opener = tracked.owner, popup = tracked.popup;
    if (!restored) {
      if (tracked.target || tracked.url !== location.href || sc.kind !== 'lookup' || sc.el !== popup
          || scope(popup).el !== opener.el || candidates(popup, name, 'field').list.length) return null;
      const target = boundLookupField(name, nth, explicit, opener);
      if (!target) return null;
      tracked.target = target;
      tracked.observer.disconnect();
      return {lookup: formName(popup)};
    }
    forgetLookup();
    if (!tracked.target || tracked.url !== location.href || (popup.isConnected && vis(popup))
        || sc.el !== opener.el || sc.kind !== opener.kind) return null;
    const current = boundLookupField(name, nth, explicit, sc), previous = tracked.target;
    return sameLookupField(previous, current) ? {scope: sc.kind, form: formName(sc.el)} : null;
  }

  function sameLookupField(previous, current) {
    if (!current || cname(current.field) !== cname(previous.field) || drole(current.field) !== drole(previous.field)) return false;
    return previous.identity
      ? current.grid?.id === previous.grid.id && current.identity?.tracking === previous.identity.tracking
        && current.identity?.recid === previous.identity.recid
      : !current.identity && current.field === previous.field;

  }

  const FOCUS_EDITOR = 'input:not([type=hidden]):not([type=checkbox]):not([type=radio]), textarea, [contenteditable=true]';
  const FOCUS_UNSAFE = 'a, [role=link], .dyn-hyperlink, button, [role=button], input[type=file], input[type=button], ' +
    'input[type=submit], input[type=checkbox], input[type=radio], [role=checkbox], [role=switch]';
  const editableFocus = (editor) => editor?.matches(FOCUS_EDITOR) && vis(editor) && !editor.disabled && !editor.readOnly
    && editor.getAttribute('aria-readonly') !== 'true' && !editor.closest(FOCUS_UNSAFE + ', ' + UPLOAD);

  function resolveCell(sc, name, index, column) {
    const grids = queryScope(sc.el, GRID).filter(g => vis(g) && cname(g) === name);
    if (grids.length !== 1) return {error: grids.length ? 'ambiguous' : 'not_found', what: 'grid'};
    const grid = grids[0], {header, body} = gridRows(grid), row = body[index];
    if (!row) return {error: 'not_found', what: 'rendered row', visible_rows: body.length};
    const cells = cellsOf(row);
    const columns = header ? cellsOf(header) : [];
    const key = column.trim().toLowerCase();
    const matches = columns.filter(c => cellName(c).toLowerCase() === key || text(c).toLowerCase() === key);
    if (matches.length > 1) return {error: 'ambiguous', what: 'column'};
    const named = matches.length ? cellName(matches[0]) : column;
    const namedCells = named ? cells.filter(c => cellName(c).toLowerCase() === named.toLowerCase()) : [];
    if (namedCells.length > 1) return {error: 'ambiguous', what: 'cell'};
    let cell = namedCells[0];
    if (!cell && matches.length) {
      const colIndex = matches[0].getAttribute('aria-colindex');
      if (colIndex) {
        const indexed = cells.filter(c => c.getAttribute('aria-colindex') === colIndex);
        if (indexed.length > 1) return {error: 'ambiguous', what: 'cell index'};
        cell = indexed[0];
      } else if (cells.length === columns.length) {
        cell = cells[columns.indexOf(matches[0])];
      }
    }
    if (!cell || !cell.matches('[role=gridcell]')) return {error: 'not_found', what: 'rendered cell'};
    return {element: cell, row, grid, control: named || column};
  }

  function focusPlan(field, nth, explicit, grid, row, column) {
    document.__pondntFocusAnchor = null;
    const sc = scope();
    const match = grid ? resolveCell(sc, grid, row, column) : locate(field, nth, 'field', explicit, sc, false);
    if (match.error) return match;
    const element = match.element || match.field;
    if (!element) return {error: 'not_found', what: 'field'};
    if (element.matches(FOCUS_UNSAFE) || element.closest(UPLOAD)
        || element.getAttribute('aria-readonly') === 'true' || element.getAttribute('aria-disabled') === 'true') {
      return {error: 'unsupported', what: 'writable focus target'};
    }
    const input = inputOf(element);
    const target = input && vis(input) ? input : element;
    target.scrollIntoView({block: 'nearest', inline: 'nearest'});
    const {x, y, width, height} = target.getBoundingClientRect();
    const control = match.control || cname(element) || field;
    const position = {x:x+width/2, y:y+height/2, control, label:grid ? column : labelOf(element),
      form:formName(sc.el), scope:sc.kind, id:element.id || '',
      ...(grid ? {grid, row, kind:'cell'} : {}), in_row:!!match.row};
    const rec = match.grid && match.row && modelRowIdentity(gridModel(match.grid), match.row, true);
    document.__pondntFocusAnchor = {element, target, sc, position, row:match.row, grid:match.grid,
      rowKey:match.row ? rowKey(match.row) : null, rec,
      neighbours:grid ? JSON.stringify(cellsOf(match.row).filter(c => c !== element).map(cellValue)) : null};
    return focusReady(false);
  }

  function focusReady(after) {
    const anchor = document.__pondntFocusAnchor;
    if (!anchor) return {error: 'not_found', what: 'focus target'};
    const {element, target, position, row, grid, rec, sc} = anchor;
    if (!element.isConnected || scope().el !== sc.el || (row && (!row.contains(element) || rowKey(row) !== anchor.rowKey))) {
      return {error: 'conflict', what: 'focus target changed'};
    }
    if (anchor.neighbours !== null &&
        JSON.stringify(cellsOf(row).filter(c => c !== element).map(cellValue)) !== anchor.neighbours) {
      return {error: 'conflict', what: 'focus row changed'};
    }
    if (rec) {
      const now = modelRowIdentity(gridModel(grid), row, true);
      if (!now || now.recid !== rec.recid || now.tracking !== rec.tracking) {
        return {error: 'conflict', what: 'focus record changed'};
      }
    }
    const active = document.activeElement;
    const focused = !!(element.contains(active) && editableFocus(active));
    if (after || focused) return {...position, focused};
    const rect = target.getBoundingClientRect();
    if (rect.left + rect.width/2 !== position.x || rect.top + rect.height/2 !== position.y) {
      return {error: 'conflict', what: 'focus target moved'};
    }
    const hit = document.elementFromPoint(position.x, position.y);
    if (!hit || !target.contains(hit)) return {error: 'covered', what: 'focus target'};
    if (hit.closest(FOCUS_UNSAFE + ', ' + UPLOAD)) return {error: 'unsupported', what: 'non-editor click target'};
    return {...position, focused: false};
  }

  function rowTarget(gridName, index, match, requiredRecid) {
    const sc = scope();
    const named = gridName ? queryScope(sc.el, GRID).filter(g => vis(g) && cname(g) === gridName) : [];
    if (named.length > 1) return {error: 'ambiguous', what: 'grid', grid: gridName};
    const g = gridName ? named[0] : findGrid(sc.el, '');
    if (!g) return {error: 'not_found', what: 'grid', scope: sc.kind,
      grids: Array.from(sc.el.querySelectorAll(GRID)).filter(vis).map(cname)};
    const {header, body} = gridRows(g);
    const labels = header ? cellsOf(header).map(c => [cellName(c), text(c).toLowerCase()]) : [];
    let row = null;
    if (match) {
      const keys = Object.keys(match);
      const model = requiredRecid && gridModel(g);
      const hits = body.filter(r => (!requiredRecid || modelRowIdentity(model, r)?.recid === requiredRecid) && keys.every(k => {
        const want = String(match[k]).trim().toLowerCase();
        const cells = cellsOf(r);
        if (k === '*') return cells.some(c => cellValue(c).trim().toLowerCase() === want);
        let c = cells.find(x => cellName(x) === k);
        if (!c) { const i = labels.findIndex(l => l[1] === k.toLowerCase()); if (i >= 0) c = cells.find(x => cellName(x) === labels[i][0]) || (cells.length === labels.length ? cells[i] : null); }  // by position only when the row has the header's cells (a marker cell shifts them)
        return !!c && cellValue(c).trim().toLowerCase() === want;
      }));
      if (hits.length > 1) return {error: 'ambiguous', what: 'row', grid: cname(g), matches: hits.length};
      row = hits[0] || null;
    } else row = body[index];
    if (!row) return {error: 'not_found', what: 'row', grid: cname(g), visible_rows: body.length};
    const target = {grid: cname(g), grid_id: g.id || '', scope: sc.kind, form: formName(sc.el),
      row: body.indexOf(row), key: rowKey(row)};
    const model = gridModel(g);
    const identity = modelRowIdentity(model, row);
    const read = readGrid(g, body.length);
    const captured = target.key ? read.rows.filter(r => r.key === target.key) : [];
    if (captured.length === 1 && captured[0].row === target.row) {
      if (sc.kind === 'lookup' && match?.['*']) target.values = captured[0].values;
      target.row_signature = uniqueRowSignature(g, read, captured[0]);
      if (identity) {
        Object.assign(target, identity);
      } else {
        // Older grids can still confirm a target that is already active in this snapshot.
        const active = activeOf(g, false, read);
        if (active && active.key === target.key && active.recid) {
          Object.assign(target, {recid: active.recid, tracking: active.tracking});
        }
      }
    }
    const cells = cellsOf(row).filter(c => cellName(c));
    const point = selectionPoint(row, cells);
    if (!row.isConnected || rowKey(row) !== target.key) {
      return {error: 'row_changed', grid: target.grid, row: target.row};
    }
    if (identity) {
      const current = modelRowIdentity(gridModel(g), row);
      if (!current || current.recid !== identity.recid || current.tracking !== identity.tracking) {
        return {error: 'row_changed', grid: target.grid, row: target.row};
      }
    }
    if (point.error) return {grid: target.grid, row: target.row, ...point};
    return {...target, ...point};
  }

  function selectionPoint(row, cells) {
    const blocksSelection = e => !!e && !!e.closest('a, [role=link], [class*=yperlink], button, [role=button], ' + CHECK);
    for (const cell of cells.filter(c => !isLink(c) && !isCheck(c))) {
      cell.scrollIntoView({block: 'nearest', inline: 'nearest'});
      const r = cell.getBoundingClientRect();
      const x = r.left + Math.min(r.width / 2, 40), y = r.top + r.height / 2;
      const hit = document.elementFromPoint(x, y);
      if (hit && cell.contains(hit) && !blocksSelection(hit)) return {x, y, cell: cellName(cell)};
    }
    // A frozen column can sit outside the grid's clipping region. A link or checkbox would act
    // on the record itself. Use only a passive point in the same rendered row.
    row.scrollIntoView({block: 'nearest', inline: 'nearest'});
    const r = row.getBoundingClientRect(), y = r.top + r.height / 2;
    for (let x = r.right - 6; x > r.left + 4; x -= 12) {
      const hit = document.elementFromPoint(x, y);
      if (hit && row.contains(hit) && !blocksSelection(hit)
          && !hit.closest('input, select, textarea, [contenteditable=true], [role=combobox]')) {
        return {x, y, cell: ''};
      }
    }
    if (cells.length && cells.every(isLink)) return {error: 'links_only', cells: cells.map(cellName)};
    return {error: 'covered'};
  }

  // The grid's viewmodel (ReactList): the grid element itself or the nearest ancestor that knows the
  // active row (live 10.0.49: the [role=grid] element carries the name but no viewmodel).
  function gridModel(g) {
    for (let h = g; h; h = h.parentElement) {
      try { const c = window.$dyn && $dyn.context(h); if (c && typeof c.getActiveRowAriaNumber === 'function') return c; } catch (x) { /* none here */ }
      if (h.matches('[data-dyn-role=Form]')) break;
    }
    return null;
  }
  const peekOf = (v) => { try { return (window.$dyn && $dyn.isObservable && $dyn.isObservable(v)) ? $dyn.peek(v) : v; } catch (x) { return undefined; } };
  function recIdFromTracking(model, tracking) {
    try {
      const value = model.getRecIdFromTrackingId(tracking);
      const validType = typeof value === 'string' || typeof value === 'bigint' || Number.isSafeInteger(value);
      if (validType && /^[1-9][0-9]*$/.test(String(value))) return String(value);
    } catch (x) { /* No usable model identity. */ }
    return null;
  }

  function gridCheckboxRead(bound, control) {
    const sc = scope();
    if (!bound?.recid || sc.kind !== bound.scope || sc.el.id !== bound.form_id
        || formName(sc.el) !== bound.form || secretName.test(control)) return null;
    const grid = document.getElementById(bound.grid_id);
    if (!grid || !sc.el.contains(grid) || !grid.matches(GRID) || !vis(grid) || cname(grid) !== bound.grid) return null;
    const model = gridModel(grid);
    const rows = gridRows(grid).body.filter(row => modelRowIdentity(model, row)?.recid === bound.recid);
    if (rows.length !== 1) return null;
    const fields = Array.from(rows[0].querySelectorAll('[data-dyn-controlname]'))
      .filter(element => cname(element) === control && vis(element) && isCheck(element));
    if (fields.length !== 1 || secretControl(fields[0])) return null;
    const checkbox = checkOf(fields[0]);
    const marked = checkbox && checkState(checkbox);
    return typeof marked === 'boolean' ? {control, scope: sc.kind, form: formName(sc.el),
      value: marked ? 'Yes' : 'No', check_state: marked, row_binding: bound} : null;
  }

  function modelRowIndex(model, row) {
    const index = model?.getRowIndexFromElement?.(row);
    if (!Number.isSafeInteger(index) || index < 0) return null;
    // The client omits the header offset when the header is hidden.
    // FixedDataTable can still render a placeholder at ARIA row 1.
    if (peekOf(model.IsHeaderVisible) === false && index > 0) {
      const parent = row.closest(GRID);
      const header = parent?.querySelector('[role=row].fixedDataTableLayout_header[aria-rowindex="1"]');
      if (header && header.closest(GRID) === parent && index === Number(row.getAttribute('aria-rowindex')) - 1) {
        return index - 1;
      }
    }
    return index;
  }

  function modelRowIdentity(model, row, includeUnsaved = false) {
    try {
      const index = modelRowIndex(model, row);
      if (index === null) return null;
      const tracking = model.getTrackingIdFromRowIndex(index);
      const validTracking = typeof tracking === 'string' || typeof tracking === 'bigint' || Number.isSafeInteger(tracking);
      if (!validTracking || tracking === '' || model.getRowIndexFromTrackingId(tracking) !== index) return null;
      const recid = recIdFromTracking(model, tracking);
      // A new row can be edited before it has a RecId. The round-trip tracking ID still binds checks to it.
      return recid || includeUnsaved ? {recid, tracking: String(tracking)} : null;
    } catch (x) { return null; }
  }

  // Rendered values can identify a record only when the entire result is present and the values
  // are unique. A recycled index or the first matching row on a virtualized page is insufficient.
  function uniqueRowSignature(g, read, row, excludeColumn) {
    if (!row) return null;
    const model = gridModel(g);
    const more = model ? peekOf(model.HasNextPage) : undefined;
    const modelCount = model ? peekOf(model.DisplayRowCount) : undefined;
    const complete = read.rowcount_hint === read.rows.length + 1
      || (more === false && modelCount === read.rows.length);
    if (!complete || more === true) return null;
    const signature = r => {
      const fields = read.columns.map((c, i) => [c.name || c.label, r.values[i]])
        .filter(([name, value]) => name && name !== excludeColumn && value && value !== '***');
      return fields.length ? JSON.stringify(fields) : null;
    };
    const wanted = signature(row);
    return wanted && read.rows.filter(r => signature(r) === wanted).length === 1 ? wanted : null;
  }
  // The record a grid's viewmodel calls active (D365 applies commands and shows details for it): its
  // aria row number, tracking id and, when rendered, its cells. null: no viewmodel (a plain grid).
  function activeOf(g, verify = false, snapshot = null) {
    const c = gridModel(g);
    if (!c) return null;
    let aria = null;
    try { aria = c.getActiveRowAriaNumber(); } catch (x) { aria = null; }
    const out = {grid: cname(g)};
    if (aria !== null && aria !== undefined && aria !== -1) out.key = String(aria);
    const trk = peekOf(c.ActiveRowTrackingId);
    if (trk !== undefined && trk !== null && trk !== '') {
      out.tracking = String(trk);
      // A tracking ID belongs to one grid load, while RecId identifies the persisted record.
      const recid = recIdFromTracking(c, trk);
      if (recid) out.recid = recid;
      // Some ListView grids number their DOM rows differently from the model's
      // ARIA helper. Join through the actual row's tracking ID where supported.
      if (typeof c.getRowIndexFromElement === 'function'
          && typeof c.getTrackingIdFromRowIndex === 'function'
          && typeof c.getRowIndexFromTrackingId === 'function') {
        const rows = gridRows(g).body.filter(row => modelRowIdentity(c, row, true)?.tracking === out.tracking);
        if (rows.length === 1 && rowKey(rows[0])) out.key = rowKey(rows[0]);
        else delete out.key;
      }
    }
    if (out.key) {
      const read = snapshot || readGrid(g, 1000);
      const hits = read.rows.filter(r => r.key === out.key);
      const row = hits.length === 1 ? hits[0] : null;
      if (row) {
        out.row = row.row;
        out.values = row.values;
        if (verify) out.row_signature = uniqueRowSignature(g, read, row);
      }
    }
    return out;
  }
  // A DetailsFormMaster can hide its pivot headers. The grid's configured primary link
  // loads the selected record; activating the bare tab only changes the visible panel.
  function listDetails(root, observing = false) {
    const wrapper = observing ? '[data-dyn-role=Form]' : '[data-dyn-role=Form].DetailsFormMaster';
    if (!root.matches(wrapper) || !window.$dyn || !root.id) return null;
    const outer = '[data-dyn-role=Form]';
    const routes = [];
    try {
      for (const pivot of root.querySelectorAll('[data-dyn-role=Pivot].pivot-noTabs')) {
        if (!vis(pivot) || pivot.closest(outer) !== root) continue;
        const model = $dyn.context(pivot);
        if (model?._typeName !== 'Pivot' || peekOf(model.ShowHeaders) !== false) continue;
        const children = Array.from(pivot.children).filter(e => drole(e) === 'PivotItem');
        const panels = children.filter(e => peekOf($dyn.context(e)?.PanelStyle) === 'Details');
        const lists = children.filter(e => peekOf($dyn.context(e)?.PanelStyle) === 'Grid');
        if (panels.length !== 1 || lists.length !== 1) continue;
        const panel = panels[0], list = lists[0];
        const panelModel = $dyn.context(panel);
        if (!panel.id || !cname(panel) ||
            (!observing && (!peekOf(panelModel.Visible) || !peekOf(panelModel.Enabled)))) continue;
        const grids = Array.from(list.querySelectorAll('[data-dyn-role=ReactList]')).map(grid => ({grid, model: gridModel(grid)}));
        const primary = grids.filter(g => g.grid.id && g.model?._typeName === 'ReactList'
          && typeof peekOf(g.model.NavigationAction) === 'function'
          && (observing || (peekOf(g.model.NavigationEnabled)
            && typeof g.model.defaultControlName === 'string' && g.model.defaultControlName)));
        if (primary.length !== 1) continue;
        routes.push({panel, list, ...primary[0], active: peekOf(model.ActiveItemName) === cname(panel),
          label: String(peekOf(primary[0].model.NavigationActionLabel) || '').trim().slice(0, 60)});
      }
    } catch (e) { return null; }
    return routes.length === 1 ? routes[0] : null;
  }

  function detailsView(root, route) {
    const tracking = peekOf(route.model.ActiveRowTrackingId);
    const hasRecord = tracking !== undefined && tracking !== null && tracking !== '';
    const active = route.active && vis(route.panel) && !vis(route.list);
    let draft = false;
    if (active && hasRecord) {
      try {
        const id = route.model.getRecIdFromTrackingId(tracking);
        draft = id === 0 || id === '0' || id === 0n;
      } catch (e) { /* no draft evidence */ }
    }
    return {form: formName(root), id: root.id, panel_id: route.panel.id, grid_id: route.grid.id,
      tracking: hasRecord ? String(tracking) : null, recid: hasRecord ? recIdFromTracking(route.model, tracking) : null,
      active, list_active: !route.active && vis(route.list) && vis(route.grid), draft,
      loaded: Array.from(root.querySelectorAll('.titleField')).some(e => vis(e) && text(e))};
  }

  function detailsTarget(root, route) {
    const view = detailsView(root, route);
    if (view.active && view.loaded && view.recid) return view;
    let dirty;
    try { dirty = $dyn.context(root)?.AreDataSourcesDirty?.(); } catch (e) { /* unknown */ }
    if (dirty !== false) return {error: 'dirty'};
    if (!vis(route.list) || !vis(route.grid) || !peekOf(route.model.Enabled) || !view.recid || !view.tracking) {
      return {error: 'record'};
    }
    const aria = String(route.model.getActiveRowAriaNumber());
    const rows = gridRows(route.grid).body.filter(r => r.getAttribute('aria-rowindex') === aria);
    const identity = rows.length === 1 && modelRowIdentity(route.model, rows[0]);
    if (!identity || identity.tracking !== view.tracking || identity.recid !== view.recid) return {error: 'record'};
    const cells = cellsOf(rows[0]).filter(e => cellName(e) === route.model.defaultControlName);
    const links = cells.length === 1 ? Array.from(cells[0].querySelectorAll('.dyn-hyperlink, [role=link], a')).filter(vis) : [];
    if (links.length !== 1) return {error: 'link'};
    const link = links[0];
    link.scrollIntoView({block: 'nearest', inline: 'nearest'});
    const rect = link.getBoundingClientRect();
    const x = rect.left + Math.min(14, rect.width / 2), y = rect.top + rect.height / 2;
    const current = modelRowIdentity(route.model, rows[0]);
    if (current?.tracking !== view.tracking || current.recid !== view.recid) return {error: 'record'};
    return link.contains(document.elementFromPoint(x, y)) ? {...view, x, y} : {error: 'covered'};
  }

  function boundGridColumns(model) {
    return Array.isArray(model?.columnInfo) ? model.columnInfo.map(col => ({
      name: col._name, type: col._typeName, source: peekOf(col.DataSourceName), field: peekOf(col.FieldName)
    })) : [];
  }

  function gridKeyRead(name, keys, limit, target = null) {
    const sc = scope();
    const grids = queryScope(sc.el, GRID).filter(g => vis(g) && cname(g) === name);
    if (sc.kind !== 'form' || grids.length !== 1 || !sc.el.id || !grids[0].id) return null;
    const [grid] = grids;
    const model = gridModel(grid);
    const columns = boundGridColumns(model);
    const matches = keys.map(key => columns.filter(col => col.name === key));
    if (matches.some(cols => cols.length !== 1 || cols[0].type !== 'Input' || !cols[0].field || !cols[0].source)) return null;
    const bindings = matches.map(cols => cols[0]);
    const source = bindings[0]?.source;
    const data = model?.DataSource?.__array;
    if (typeof source !== 'string' || bindings.some(col => col.source !== source || typeof col.field !== 'string')
        || !Array.isArray(data)) return null;

    const scopeId = {form_id: sc.el.id, grid_id: grid.id};
    const count = peekOf(model.DisplayRowCount), more = peekOf(model.HasNextPage);
    if (more === true) return {...scopeId, more, count};
    if (more !== false || peekOf(model.HasPreviousPage) === true || count !== data.length || count > limit) {
      return {...scopeId, incomplete: true};
    }
    const values = [];
    for (const row of data) {
      const fields = row?._properties;
      const sourceName = peekOf(fields?.dataSourceName_internal);
      if (sourceName !== source && sourceName !== source + '_ds') return null;
      const key = bindings.map(col => peekOf(fields[col.field]));
      if (key.some(value => typeof value !== 'string' || value === '***')) return null;
      values.push(key);
    }
    if (!target) return {...scopeId, values};
    const {index, key, form_id, grid_id} = target;
    if (form_id !== scopeId.form_id || grid_id !== scopeId.grid_id || !Number.isSafeInteger(index)
        || !values[index] || values[index].some((value, i) => value !== key[i])) return null;
    const wanted = key.map(value => value.trim());
    if (values.filter(row => row.every((value, i) => value.trim() === wanted[i])).length !== 1) return null;
    const tracking = model.getTrackingIdFromRowIndex?.(index);
    const recid = tracking != null && tracking !== '' && model.getRowIndexFromTrackingId?.(tracking) === index
      && String(tracking) === String(peekOf(data[index]._properties.MasterTrackingId))
      && recIdFromTracking(model, tracking);
    if (!recid) return null;

    // Bring a far-off model row into the viewport. The caller still resolves
    // the rendered row and verifies the active RecId after clicking it.
    const rows = gridRows(grid).body;
    const middle = rows[Math.floor(rows.length / 2)];
    const current = middle && modelRowIndex(model, middle);
    if (!Number.isSafeInteger(current) || rows.some(row => modelRowIndex(model, row) === index)) return {recid};
    const height = middle.getBoundingClientRect().height;
    if (height < 2) return {recid};
    const delta = (index - current) * height;
    const scroll = scrollerOf(grid);
    const fixed = !scroll && grid.querySelector('.fixedDataTableLayout_rowsContainer');
    if (scroll) scroll.scrollTop += delta;
    else if (fixed) fixed.dispatchEvent(new WheelEvent('wheel', {deltaY: delta, deltaMode: 0, bubbles: true, cancelable: true}));
    else return {recid};
    return {recid, scrolled: true};
  }

  // Record the current unbound selectors when D365 restricts a form to a
  // subset of its records. Bound business fields must never be replayed.
  function saveView(names) {
    const sc = scope();
    if (sc.kind !== 'form' || !sc.el.id || !window.$dyn) return null;
    const controls = queryScope(sc.el, '[data-dyn-role=ComboBox]').filter(e => vis(e) && !e.closest(GRID));
    const values = new Map();
    for (const name of names) {
      const hits = controls.filter(e => cname(e) === name);
      if (hits.length !== 1 || secretControl(hits[0])) return null;
      const [element] = hits;
      let model;
      try { model = $dyn.context(element); } catch (err) { return null; }
      if (model?._typeName !== 'ComboBox' || ['DataSourceName', 'FieldName', '_DataSourceName', '_FieldName']
        .some(prop => !!peekOf(model[prop]))) return null;
      const value = valueOf(element);
      if (!value || value === '***') return null;
      values.set(name, value);
    }
    return {form: formName(sc.el), form_id: sc.el.id, values: Object.fromEntries(values)};
  }

  // New clears detail-only enum values on the previously active cached row. Bind that
  // transition to this form, datasource and draft object before the user edits anything.
  const DIRECTIVE_NEW = Symbol.for('boring-pondnt.directive-new');
  const directiveEnums = ['WorkType', 'WarehouseGroupAll', 'locationDirectiveScope_dataMethod'];
  function directiveNew(phase) {
    const sc = scope();
    if (sc.kind !== 'form' || formName(sc.el) !== 'WHSLocDirTable') return false;
    const form = window.$dyn?.context(sc.el), collections = form?.DataSource?._relatedCollections;
    const ds = collections?.WHSLocDirTable;
    const prior = sc.el[DIRECTIVE_NEW];
    delete sc.el[DIRECTIVE_NEW];
    if (!ds || ds._pendingCollectionChange || form.AreDataSourcesDirty?.() !== false
        || !Object.values(collections).every(c => peekOf(c.IsDirty) === false)) return false;
    const items = peekOf(ds.items), tracking = peekOf(ds.activeRecord_mastertrackingid);
    if (!Array.isArray(items) || !tracking) return false;
    const rows = items.filter(r => peekOf(r._properties?.MasterTrackingId) === tracking);
    if (rows.length !== 1) return false;
    const row = rows[0], props = row._properties, id = peekOf(props.RecId);
    if (phase === 'before' && /^[1-9][0-9]*$/.test(id)) {
      const fields = Object.fromEntries(directiveEnums.map(k => [k, peekOf(props[k])]));
      sc.el[DIRECTIVE_NEW] = {ds, row, id, fields};
      return true;
    }
    if (phase !== 'after' || id !== '0' || prior?.ds !== ds || row === prior.row
        || !items.includes(prior.row) || peekOf(prior.row._properties.RecId) !== prior.id) return false;
    const cleared = Object.fromEntries(Object.entries(prior.fields).filter(([k, v]) =>
      typeof v === 'string' && v !== '' && peekOf(prior.row._properties[k]) === ''));
    sc.el[DIRECTIVE_NEW] = {ds, prior:prior.row, priorId:prior.id, draft:row, cleared,
      emptyWarehouse:Object.hasOwn(props, 'InventLocationId') && peekOf(props.InventLocationId) === undefined};
    return true;
  }

  // A grid's recId_internal can change across fresh form sessions. Compare the
  // business RecId and bound fields from the actual directive datasource.
  function directiveRecords(inserted) {
    const sc = scope();
    if (sc.kind !== 'form' || formName(sc.el) !== 'WHSLocDirTable') return null;
    const ds = window.$dyn?.context(sc.el)?.DataSource?._relatedCollections?.WHSLocDirTable;
    if (!ds || ds._pendingCollectionChange) return null;
    const items = peekOf(ds.items), tracking = peekOf(ds.activeRecord_mastertrackingid);
    if (!Array.isArray(items) || !items.length || items.length > 1000 || !tracking) return null;
    const metadata = new Set(['dataSourceName_internal', 'recId_internal', 'MasterTrackingId',
      'next_MasterTrackingId', 'previous_MasterTrackingId']);
    const records = {};
    for (const row of items) {
      const props = row?._properties;
      const id = peekOf(props?.RecId);
      if (typeof id !== 'string' || !/^[1-9][0-9]*$/.test(id) || records[id]) return null;
      const names = Object.keys(props).filter(k => !metadata.has(k) && !k.startsWith('_RESERVED_') && !k.startsWith('_VIRTUALIZED_')).sort();
      if (!names.includes('LocDirName') || !names.includes('WorkType')) return null;
      const fields = {};
      for (const name of names) {
        if (!Object.hasOwn(props, name) || secretName.test(name)) return null;
        const v = peekOf(props[name]);
        if (v !== undefined && v !== null && !['string','number','boolean'].includes(typeof v)) return null;
        fields[name] = v === undefined ? [] : v;
      }
      records[id] = fields;
    }
    const active = items.filter(row => peekOf(row._properties.MasterTrackingId) === tracking);
    if (active.length !== 1) return null;
    const id = peekOf(active[0]._properties.RecId);
    const result = {active:id, tracking:String(tracking), records};
    const proof = sc.el[DIRECTIVE_NEW];
    if (inserted && proof?.ds === ds && proof.draft === active[0] && items.includes(proof.prior)
        && peekOf(proof.prior._properties.RecId) === proof.priorId) {
      // Keep the observed representation as well. A second edit during fresh readback
      // must still change the original snapshot, even if its value matches the fresh one.
      const observed = [];
      for (const [k,v] of Object.entries(proof.cleared)) {
        if (records[proof.priorId][k] === '') {
          observed.push(k);
          records[proof.priorId][k] = v;
        }
      }
      if (proof.emptyWarehouse && Array.isArray(records[id].InventLocationId)) {
        observed.push('InventLocationId');
        records[id].InventLocationId = '';
      }
      result.newCacheDefaults = observed;
    }
    return result;
  }

  function saveDetails(keys, expected) {
    const sc = scope();
    if (sc.kind !== 'form' || !sc.el.id || !window.$dyn) return null;
    const controls = queryScope(sc.el, '[data-dyn-controlname]')
      .filter(e => vis(e) && !e.closest(GRID) && !e.closest('[role=columnheader]'));
    const fields = new Map();
    for (const name of new Set([...keys, ...expected])) {
      const hits = controls.filter(e => cname(e) === name && (inputOf(e) || isCheck(e)));
      if (hits.length !== 1 || secretControl(hits[0])) return null;
      const [element] = hits;
      let model;
      try { model = $dyn.context(element); } catch (err) { return null; }
      const readBinding = prop => {
        const value = peekOf(model?.[prop]);
        return typeof value === 'string' && value ? value : peekOf(model?.['_' + prop]);
      };
      const source = readBinding('DataSourceName'), field = readBinding('FieldName');
      if (typeof source !== 'string' || !source || typeof field !== 'string' || !field) return null;
      fields.set(name, {source, field, value: valueOf(element)});
    }
    const source = fields.get(keys[0])?.source;
    if (!source || [...fields.values()].some(field => field.source !== source)) return null;
    const routes = [];
    for (const grid of queryScope(sc.el, GRID).filter(vis)) {
      const name = cname(grid);
      if (!name) continue;
      const columns = boundGridColumns(gridModel(grid));
      const bound = keys.map(key => columns.filter(col => col.name && col.source === source
        && col.field === fields.get(key).field && !secretName.test(col.name)));
      if (bound.every(cols => cols.length === 1)
          && new Set(bound.map(cols => cols[0].name)).size === keys.length) {
        routes.push({grid: name, columns: bound.map(cols => cols[0].name)});
      }
    }
    if (routes.length !== 1) return null;
    return {form_id: sc.el.id, route: routes[0], source,
      bindings: Object.fromEntries([...fields].map(([name, field]) => [name, field.field])),
      values: Object.fromEntries([...fields].map(([name, field]) => [name, field.value]))};
  }

  function recordAction(gridName) {
    const sc = scope();
    let dirty = null, dirtySources = null;
    try {
      const form = window.$dyn?.context(sc.el);
      const value = form?.AreDataSourcesDirty?.();
      if (typeof value === 'boolean') dirty = value;
      const collections = Object.entries(form?.DataSource?._relatedCollections || {});
      if (collections.length && collections.every(([, c]) => typeof peekOf(c.IsDirty) === 'boolean')) {
        dirtySources = collections.filter(([, c]) => peekOf(c.IsDirty)).map(([name]) => name);
      }
    } catch (x) { /* No scoped dirty readback. */ }
    const grids = [];
    for (const g of queryScope(sc.el, GRID).filter(vis)) {
      if (!cname(g) || (gridName && cname(g) !== gridName)) continue;
      const model = gridModel(g);
      if (!model) continue;
      const modelCount = peekOf(model.DisplayRowCount);
      const count = Number.isSafeInteger(modelCount) && modelCount >= 0 ? modelCount : null;
      const read = gridName ? readGrid(g, 1000) : {rows: []};
      const active = activeOf(g, false, read);
      const row = active?.key && gridRows(g).body.filter(r => rowKey(r) === active.key);
      const mapped = row?.length === 1 ? modelRowIdentity(model, row[0], true) : null;
      let tracking = mapped?.tracking === active?.tracking ? mapped?.tracking : null;
      // Scrolling the grid can hide its active row. New only needs that model record's identity.
      if (!gridName && !tracking && active?.tracking) {
        try {
          const id = peekOf(model.ActiveRowTrackingId);
          const index = model.getRowIndexFromTrackingId(id);
          if (Number.isSafeInteger(index) && index >= 0 && model.getTrackingIdFromRowIndex(index) === id) {
            tracking = active.tracking;
          }
        } catch (x) { /* No model identity for the off-screen active row. */ }
      }
      let draft = false;
      const recid = tracking ? recIdFromTracking(model, peekOf(model.ActiveRowTrackingId)) : null;
      if (tracking) {
        try {
          const id = model.getRecIdFromTrackingId(peekOf(model.ActiveRowTrackingId));
          draft = id === 0 || id === '0' || id === 0n;
        } catch (x) { /* The model did not identify an unsaved row. */ }
      }
      const editable = {};
      if (tracking && gridName && row?.length === 1 && active?.values) {
        const cells = cellsOf(row[0]);
        for (const [index, column] of read.columns.entries()) {
          if (!column.name || secretName.test(column.name)) continue;
          const cell = cells.find(c => cellName(c) === column.name);
          const control = cell?.matches('[data-dyn-controlname]') ? cell : cell?.querySelector('[data-dyn-controlname]');
          if (control && (isCheck(control) || inputOf(control)) && !readOnly(control) && !secretControl(control)) {
            editable[column.name] = active.values[index];
          }
        }
      }
      const has_next = peekOf(model.HasNextPage);
      const data = model.DataSource?.__array;
      const loaded = !gridName && has_next === true && count <= 1000 && Array.isArray(data) && data.length === count
        ? data.map(row => peekOf(row?._properties?.MasterTrackingId)).filter(id => id != null && id !== '').map(String)
        : null;
      grids.push({grid: cname(g), grid_id: g.id, count, tracking, draft, recid, has_next,
        ...(loaded?.length === count && new Set(loaded).size === count ? {loaded} : {}),
        columns: read.columns, values: tracking ? active.values : undefined, editable});
    }
    const route = !gridName && sc.kind === 'form' && listDetails(sc.el, true);
    return {scope: sc.kind, form: formName(sc.el), form_id: sc.el.id, dirty, dirty_sources: dirtySources, grids,
      ...(route ? {details: detailsView(sc.el, route)} : {})};
  }

  // What a press or a row selection can move, read before and after it: the visible forms, the
  // dialog or popup in front, the active record (caption and every viewmodel grid's active row), the
  // pane (expanded action tab, open menu, expanded FastTabs and selected tabs) and a digest of the
  // scope's fields (values and read-only state: Edit, Calculate). Compared by the caller.
  function context() {
    const sc = scope();
    const forms = Array.from(new Set(Array.from(document.querySelectorAll('[data-dyn-form-name]')).filter(vis)
      .map(f => f.getAttribute('data-dyn-form-name'))));
    const visForms = Array.from(document.querySelectorAll('[data-dyn-role=Form]')).filter(vis);
    const main = visForms.length ? visForms.reduce((x, y) => area(y) > area(x) ? y : x) : document.body;
    const caption = Array.from(main.querySelectorAll('.titleField')).filter(vis).map(text)[0] || '';
    const rows = {};
    for (const root of new Set([main, sc.el])) {
      for (const g of queryScope(root, GRID).filter(vis)) {
        const a = activeOf(g);
        if (a && (a.recid || a.tracking || a.key)) rows[a.grid] = a.recid || a.tracking || a.key;
      }
    }
    for (const t of queryScope(sc.el, TREE).filter(vis)) {
      const sel = Array.from(t.querySelectorAll('li[role=treeitem][aria-selected=true]')).map(li => li.getAttribute('data-dyn-id'));
      rows['tree:' + cname(t)] = sel.join(',');
    }
    const pane = {action_tab: '', tabs: [], menu: openMenus().length > 0,
      tree_open: queryScope(sc.el, TREE + ' li[role=treeitem][aria-expanded=true]').length};
    for (const t of queryScope(main, '[data-dyn-role=AppBarTab]')) {
      const h = vis(t) && tabHeader(t);
      if (h && h.getAttribute('aria-expanded') === 'true') { pane.action_tab = cname(t); break; }
    }
    for (const t of queryScope(sc.el, '[data-dyn-role=TabPage], [data-dyn-role=SectionPage], [data-dyn-role=PivotItem], [data-dyn-role=Tab]')) {
      if (!controlVisible(t)) continue;
      const h = tabHeader(t);
      const ex = t.getAttribute('aria-expanded') || (h && h.getAttribute('aria-expanded'));
      const sel = h && h.getAttribute('aria-selected');
      if (ex === 'true' || sel === 'true') pane.tabs.push(cname(t));
    }
    const c = controls(sc.el, false);
    const flat = JSON.stringify([c.fields, Object.keys(c.readonly)]);
    let h = 5381;
    for (let i = 0; i < flat.length; i++) h = ((h * 33) ^ flat.charCodeAt(i)) >>> 0;
    return {forms, dialog: sc.kind === 'form' || sc.kind === 'page' ? '' : sc.kind + ':' + formName(sc.el),
      record: {caption, rows}, pane, fields: h.toString(16)};
  }

  function status(site, watchError) {
    if (/(^|\.)login\.(microsoftonline|live|windows)\.(com|net)$/.test(location.hostname)) return 'signin';
    if (location.href === 'about:blank') return 'idle';
    if (document.readyState !== 'complete') return 'busy';
    if (site && location.origin !== new URL(site).origin) return 'outside';
    if (watchError) {
      const error = foregroundError();
      if (error) return error;
    }
    if (typeof $dyn === 'undefined' || !$dyn.clientBusy) return 'busy';
    if ($dyn.clientBusy()) return 'busy';
    // "Processing operation" (a SysBoxForm lightbox with div.progressBar[role=progressbar]) can outlast
    // clientBusy(); while it runs the main area also carries aria-busy (captured 2026-10-23, journal post)
    if (Array.from(document.querySelectorAll('.primaryConductor[aria-busy=true]')).some(vis)) return 'busy';
    const progress = Array.from(document.querySelectorAll('[role=dialog]')).filter(vis)
      .some(d => d.querySelector('[role=progressbar], [data-dyn-role=ProgressBar]'));
    return progress ? 'busy' : 'idle';
  }

  switch (op) {
    case 'status': return status(a[0], a[1]);
    case 'markErrorBoxes': return markErrorBoxes();
    case 'state': return state(!!a[0], a[1] || 20, a[2] === 'legacy');
    case 'radioOption': {
      const {field} = locate(a[0], a[1], 'field', a[2], scope(), false);
      if (!field || !field.id || field.id !== a[4]) return {error: 'field_changed'};
      const items = radios(field), options = items.map(radioLabel);
      const hits = items.filter(r => radioLabel(r) && radioLabel(r).toLowerCase() === a[3].trim().toLowerCase());
      if (hits.length !== 1) return {error: hits.length ? 'ambiguous' : 'not_found', options};
      const r = hits[0];
      if (r.matches(':disabled') || r.getAttribute('aria-disabled') === 'true') return {error: 'disabled'};
      const target = Array.from(r.labels || []).find(l => field.contains(l) && vis(l)) || r;
      target.scrollIntoView({block:'nearest', inline:'nearest'});
      const box = target.getBoundingClientRect(), x = box.left + box.width/2, y = box.top + box.height/2;
      const hit = document.elementFromPoint(x,y);
      if (!hit || !(hit === r || target.contains(hit))) return {error:'covered'};
      return {x, y, selected:r.checked};
    }
    case 'directiveNew': return directiveNew(a[0]);
    case 'directiveRecords': return directiveRecords(a[0] === true);
    case 'locate': return locate(a[0], a[1] || 0, a[2] || 'any', !!a[3], scope(), true, a[4] === true);
    case 'verticalPivot': {
      const sc = scope(), panel = document.getElementById(a[0].panel);
      if (!panel || !sc.el.contains(panel) || !panel.closest('[data-dyn-role=VerticalTabs]')) return null;
      const header = tabHeader(panel);
      if (!header || header.id !== a[0].header || !enabled(panel)) return null;
      const r = header.getBoundingClientRect();
      const hit = document.elementFromPoint((r.left + r.right) / 2, (r.top + r.bottom) / 2);
      return {selected: header.getAttribute('aria-selected') === 'true' && vis(panel),
        focused: header.contains(document.activeElement) && header.contains(hit)};
    }
    case 'focusPlan': return focusPlan(a[0], a[1], a[2], a[3], a[4], a[5]);
    case 'focusReady': return focusReady(a[0]);
    case 'focusTarget': {
      if (location.origin !== a[0]) return null;
      const active = document.activeElement;
      if (!active || active === document.body || !vis(active)) return null;
      const sc = scope();
      const owner = active.closest('[data-dyn-controlname]');
      const rect = active.getBoundingClientRect();
      return {x:(rect.left + rect.right) / 2, y:(rect.top + rect.bottom) / 2, kind:'focus',
        control:owner ? cname(owner) : '', label:owner ? labelOf(owner) : '', form:formName(sc.el),
        scope:sc.kind, in_row:!!active.closest('[role=row]'),
        password:active.type === 'password' || (owner ? secretControl(owner) : true)};
    }
    case 'clickForm': {
      if (location.origin !== a[0]) return null;
      const sc = scope();
      const hit = document.elementFromPoint(a[1], a[2]);
      const owner = hit?.closest('[data-dyn-controlname]');
      return {x:a[1], y:a[2], kind:'point', form:formName(sc.el), scope:sc.kind,
        control:owner ? cname(owner) : '', label:owner ? labelOf(owner) : '',
        in_row:!!hit?.closest('[role=row]')};
    }
    case 'setWatch': return setWatch(a[0], a[1], a[2], a[3]);
    case 'lookupOwner': return lookupOwner(a[0], a[1]);
    case 'lookupResume': return lookupResume(!!a[0], a[1], a[2], !!a[3]);
    case 'grid': { const sc = scope(); const g = findGrid(sc.el, a[0]);
      return g ? readGrid(g, a[1] || 50) : {error: 'not_found', what: 'grid', scope: sc.kind,
        grids: Array.from(sc.el.querySelectorAll(GRID)).filter(vis).map(cname)}; }
    case 'row': return rowTarget(a[0] || '', a[1] || 0, a[2] || null, a[3]);
    case 'gridKeyRead': return gridKeyRead(a[0], a[1], a[2], a[3]);
    case 'saveDetails': return saveDetails(a[0], a[1]);
    case 'context': return context();
    case 'detailsView': {
      const sc = scope();
      const route = sc.kind === 'form' && listDetails(sc.el);
      return route ? detailsView(sc.el, route) : null;
    }
    case 'navigation': {
      const sc = scope();
      // D365 retains the preceding conductor form in the DOM, hidden, while a child is open.
      const form = '[data-dyn-role=Form]';
      const roots = Array.from(document.querySelectorAll(form)).filter(e => !e.parentElement?.closest(form));
      const index = roots.indexOf(sc.el);
      const parent = sc.kind === 'form' ? roots[index - 1] : roots[roots.length - 1];
      const instance = (e, kind) => e && e.id && formName(e) ? {id: e.id, form: formName(e), scope: kind} : null;
      const old = a[0] ? document.getElementById(a[0]) : null;
      const route = sc.kind === 'form' && listDetails(sc.el, true);
      return {front: instance(sc.el, sc.kind), parent: instance(parent, 'form'),
        ...(route ? {details: detailsView(sc.el, route)} : {}),
        root: sc.kind === 'form' && index === 0,
        old_visible: !!old && vis(old) && !old.closest('[aria-hidden=true], [hidden]')};
    }
    case 'saveView': return saveView(a[0]);
    case 'recordAction': return recordAction(a[0]);
    case 'gridCheckboxRead': return gridCheckboxRead(a[0], a[1]);
    case 'dropDialog': {
      const sc = scope();
      const trigger = document.getElementById(a[0]);
      const host = trigger?.closest(DROP_BUTTON);
      const before = a[2];
      if (sc.kind !== 'dialog' || drole(sc.el) !== 'DropDialogPopup' ||
          !host || cname(host) !== a[1] || !vis(trigger) || sc.el.contains(trigger)) return null;
      const newPopups = dropPopups().filter(p => !before.popups.includes(p.id));
      const newlyExpanded = expandedDropButtons().filter(b => !before.expanded.includes(b.id));
      if (newPopups.length !== 1 || newPopups[0] !== sc.el ||
          newlyExpanded.length !== 1 || newlyExpanded[0] !== trigger) return null;
      // Some D365 action flyouts omit aria-controls; any supplied references must include the popup.
      for (const control of new Set([trigger, host])) {
        const references = (control.getAttribute('aria-controls') || '').trim().split(/\s+/).filter(Boolean);
        if (references.length && !references.some(id => {
          const node = document.getElementById(id);
          return !!node && (sc.el.contains(node) || (node.contains(sc.el) && !node.contains(trigger)
            && !node.matches('html,body,[data-dyn-role=Form]')));
        })) return null;
      }
      return {scope: sc.kind, form: formName(sc.el)};
    }
    case 'treeNode': return treeNode(a[0] || '', a[1] === undefined ? null : a[1], a[2]);
    case 'active': { const sc = scope();
      const grids = queryScope(sc.el, GRID).filter(g => vis(g) && cname(g) === a[0] && (!a[1] || g.id === a[1]));
      if (grids.length !== 1) return {error: grids.length ? 'ambiguous' : 'not_found', what: 'grid', scope: sc.kind};
      const g = grids[0];
      return {scope: sc.kind, form: formName(sc.el), grid_id: g.id || '',
        ...(activeOf(g, true) || {grid: cname(g), unknown: true})}; }
    case 'focusedAt': {  // does the keyboard focus sit in the control at (x, y)? typing goes there, nowhere else
      const hit = document.elementFromPoint(a[0], a[1]), f = document.activeElement;
      if (!hit || !f || f === document.body) return false;
      const ctl = hit.closest('[data-dyn-controlname]');
      return hit === f || hit.contains(f) || f.contains(hit) || (!!ctl && ctl.contains(f));
    }
    case 'gridScroll': { const sc = scope(); const g = findGrid(sc.el, a[0]);
      if (!g) return {error: 'not_found', what: 'grid', scope: sc.kind};
      const s = scrollerOf(g);
      const fdt = !s && g.querySelector('.fixedDataTableLayout_rowsContainer');
      if (fdt) {  // FixedDataTable grids hide their overflow and scroll on wheel events: send one to the
        // rows (a DOM event, not a mouse: no focus, no selection change). Progress: the last rendered row.
        const last = () => Math.max(0, ...Array.from(g.querySelectorAll('[role=row][aria-rowindex]')).map(r => +r.getAttribute('aria-rowindex') || 0));
        const before = last();
        fdt.dispatchEvent(new WheelEvent('wheel', {deltaY: a[1] === 'top' ? -1e7 : Math.max(24, Math.floor(fdt.clientHeight * 0.8)),
          deltaMode: 0, bubbles: true, cancelable: true}));
        return {scrollable: true, wheel: true, before, after: before};  // it redraws on its next frame: new rows tell
      }
      if (!s) return {scrollable: false};
      const before = s.scrollTop;
      s.scrollTop = a[1] === 'top' ? 0 : before + Math.max(24, Math.floor(s.clientHeight * 0.8));
      s.dispatchEvent(new Event('scroll'));
      return {scrollable: true, before, after: s.scrollTop, height: s.scrollHeight, client: s.clientHeight}; }
    case 'scope': { const sc = scope(); return {scope: sc.kind, form: formName(sc.el)}; }
    case 'tipButton': { const q = document.getElementById(a[0]);
      if (!q?.matches('.qtip') || !vis(q)) return {error: 'gone'};
      // A teaching tip can offer a documentation link before its acknowledgement.
      const label = b => text(b) || (b.getAttribute('aria-label') || '').trim();
      const buttons = Array.from(q.querySelectorAll('button, [role=button]')).filter(b =>
        !b.closest('a, [role=link]') && vis(b) && enabled(b) && /^got it!?$/i.test(label(b)));
      if (buttons.length !== 1) return {error: 'no_unique_acknowledgement'};
      const b = buttons[0], r = b.getBoundingClientRect();
      const x = r.left + r.width / 2, y = r.top + r.height / 2;
      const hit = document.elementFromPoint(x, y);
      if (!b.contains(hit) || hit.closest('a, [role=link]')) return {error: 'covered'};
      return {x, y, label: label(b), text: firstLine(q).slice(0, 80)}; }
    case 'restPoint': {  // somewhere inert in the current form for the pointer to rest (no link, button, row, tooltip)
      const sc = scope(), r = sc.el.getBoundingClientRect();
      const busy = (e) => !e || !!e.closest('a, button, input, textarea, [role=row], [role=link], [role=button], ' +
        '[role=gridcell], [role=menuitem], [role=tooltip], .qtip, [title], [data-dyn-role$=Button], [class*=yperlink]');
      const xs = [0.98, 0.9, 0.75, 0.5], ys = [0.98, 0.9, 0.75, 0.5];
      for (const fy of ys) for (const fx of xs) {
        const x = r.left + (r.width - 2) * fx, y = r.top + (r.height - 2) * fy;
        if (x < 0 || y < 0 || x >= innerWidth || y >= innerHeight) continue;
        if (!busy(document.elementFromPoint(x, y))) return {x, y};
      }
      return {error: 'none'}; }
    case 'messages': return messages();

    case 'batchDialog': {
      const sc = scope();
      if (sc.kind !== 'dialog' || !sc.el.id || !/^(Ok|OkButton)$/i.test(a[0])) return null;
      const identity = {id: sc.el.id, form: formName(sc.el)};
      const fields = queryScope(sc.el, '[data-dyn-controlname="Fld2_1"]').filter(e =>
        labelOf(e).trim().toLowerCase() === 'batch processing' && isCheck(e));
      if (fields.length !== 1) return null;
      const [field] = fields;
      if (vis(field)) return {...identity, field: cname(field), value: valueOf(field), readonly: readOnly(field)};
      const tab = field.closest(TAB);
      if (!tab || cname(tab) !== 'TabPg_1' || !tabHeader(tab)) return null;
      return {...identity, tab: cname(tab)};
    }
    case 'pressScope': {
      const sc = scope(), key = Symbol.for('boring-pondnt.press-scope');
      const scoped = ['form', 'dialog'].includes(sc.kind) && !sc.el.matches(ACTION_CENTER + ',' + MESSAGE_DETAILS_PANE);
      document[key] = scoped ? sc.el : null;
      return scoped;
    }
    case 'pressScopeClosed': {
      const key = Symbol.for('boring-pondnt.press-scope'), original = document[key];
      delete document[key];
      return !!original && (!original.isConnected || !vis(original) || !!original.closest('[aria-hidden=true], [hidden]'));
    }
    case 'actionCenterMessages': return actionCenterMessages();
    case 'expectNumeric': {
      const sc = scope(), numeric = e => e && ['Integer', 'Int64', 'Real'].includes(drole(e));
      const fields = a[0].filter(key => {
        const match = /^(.*)\[(\d+)\]$/.exec(key);
        const info = locate(match ? match[1] : key, match ? Number(match[2]) : 0, 'field', !!match, sc, false);
        return numeric(info.field);
      });
      const grid = findGrid(sc.el, a[1] || '');
      const row = grid && gridRows(grid).body[0];
      const columns = row ? cellsOf(row).filter(cell => numeric(cell) || numeric(cell.querySelector('[data-dyn-role]')))
        .map(cellName) : [];
      return {numeric_fields: fields, numeric_columns: columns};
    }
    case 'labels': { const sc = scope(); const out = {};
      for (const e of queryScope(sc.el, '[data-dyn-controlname]')) {
        if (!vis(e)) continue;
        const l = labelOf(e); if (l && !(cname(e) in out)) out[cname(e)] = l.slice(0, 80); }
      return out; }
    case 'gridCombo': return gridCombo(a[0], a[1]);
    case 'listOpen': {
      if (a[0] === 'lookup') return scope().kind === 'lookup';
      const selector = a[0] === 'combo' ? '.comboBox-list' :
        a[0] === 'filter' ? '.quickFilter-dropdown' : '';
      return !!selector && Array.from(document.querySelectorAll(selector)).some(vis); }
    case 'comboOption': {
      const opts = Array.from(document.querySelectorAll('.comboBox-list li[role=option], [role=listbox].comboBox-list [role=option]')).filter(vis);
      const names = opts.map(o => text(o));
      const hits = opts.filter((_, i) => names[i].toLowerCase() === String(a[0]).trim().toLowerCase());
      if (hits.length !== 1) return {error: hits.length ? 'ambiguous' : 'not_found', options: names};
      const picked = hits[0];
      // a long list scrolls in its popup: an option below the fold is clipped and its centre lies
      // outside the visible list, so the click would miss it (Activity code, test box, 2026-10-26)
      picked.scrollIntoView({block: 'nearest'});
      const r = picked.getBoundingClientRect(), x = r.left + r.width / 2, y = r.top + r.height / 2;
      const hit = document.elementFromPoint(x, y);
      if (!hit || !(hit === picked || picked.contains(hit))) return {error: 'covered', options: names};
      return {x, y}; }
    case 'filterBinding': {
      const sc = scope();
      const elements = Array.from(sc.el.querySelectorAll('[data-dyn-role=QuickFilter]')).filter(vis);
      if (elements.length > 1) return {error: 'ambiguous', columns: []};
      if (elements.length !== 1 || !window.$dyn) return null;
      let model;
      try { model = $dyn.context(elements[0]); } catch (e) { return null; }
      if (model?._typeName !== 'QuickFilter') return null;
      const names = peekOf(model.FieldList), labels = peekOf(model.FieldLabels);
      if (!Array.isArray(names) || !Array.isArray(labels) || names.length !== labels.length || !names.length) return null;
      const column = a[0].trim();
      const target = peekOf(model.TargetControlName);
      if (a[1] && a[1] !== target) return null;
      let indexes = names.flatMap((name, i) => name === column ? [i] : []);
      if (!indexes.length) {
        // Reference fields can have a different QuickFilter name than the grid control.
        // Use the header of this filter's own grid and require one exact offered label.
        const grids = Array.from(sc.el.querySelectorAll(GRID)).filter(g => vis(g) && cname(g) === target);
        const header = grids.length === 1 ? gridRows(grids[0]).header : null;
        const cells = header ? cellsOf(header).filter(c => cellName(c) === column) : [];
        if (cells.length > 1) return {error: 'ambiguous', columns: labels};
        const label = cells.length === 1 ? text(cells[0]) : column;
        indexes = labels.flatMap((offer, i) => label && String(offer).trim().toLowerCase() === label.toLowerCase() ? [i] : []);
      }
      if (indexes.length !== 1) return {error: indexes.length ? 'ambiguous' : 'not_found', columns: labels};
      const i = indexes[0];
      return {field: names[i], label: labels[i]};
    }
    case 'quickfilter': { const sc = scope();
      const boxes = Array.from(sc.el.querySelectorAll('[data-dyn-role=QuickFilter]')).filter(vis);
      if (boxes.length > 1) return {error: 'ambiguous', what: 'quick filter'};
      const qf = boxes[0];
      const i = qf && qf.querySelector('input');
      if (!i) return {error: 'not_found', what: 'quick filter', scope: sc.kind, form: formName(sc.el)};
      const marker = Symbol.for('boring-pondnt.quick-filter');
      if (a[0] === 'capture') document[marker] = i;
      if (a[0] === 'focused' || a[0] === 'cleared') {
        return document[marker] === i && (a[0] === 'focused' ? document.activeElement === i : i.value === '');
      }
      const r = i.getBoundingClientRect();
      const point = {x: r.left + r.width / 2, y: r.top + r.height / 2};
      return a[0] ? {...point, control:cname(qf), form:formName(sc.el), scope:sc.kind} : point; }
    case 'filteroption': {
      const opts = Array.from(document.querySelectorAll('.quickFilter-dropdown li[role=option]')).filter(vis);
      const names = opts.map(o => text(o.querySelector('.quickFilter-listFieldName') || o));
      const want = (a[0] || '').trim().toLowerCase();
      const matches = want ? names.flatMap((name, i) => name.toLowerCase() === want ? [i] : []) : [0];
      if (matches.length > 1) return {error: 'ambiguous', what: 'filter column', columns: names};
      const k = matches[0];
      if (!opts[k]) return {error: 'not_found', what: 'filter column', columns: names};
      const r = opts[k].getBoundingClientRect(); return {x: r.left + r.width / 2, y: r.top + r.height / 2, column: names[k]}; }
    case 'whsform': {  // the in-form WHS app simulator (action:WHSWorkExecute): its controls by protocol name
      const f = Array.from(document.querySelectorAll('[data-dyn-form-name=WHSWorkExecute]')).filter(vis).pop();
      if (!f) return null;
      const hdr = f.querySelector('.dialog-caption');
      const skip = /^(SystemDefined|\$Dialog|NonProductionNotification|MinWidth)/;
      const controls = [];
      for (const e of f.querySelectorAll('[data-dyn-controlname]')) {
        const name = cname(e), role = e.getAttribute('data-dyn-role');
        if (skip.test(name) || role === 'Group' || !vis(e)) continue;
        const c = {name, role};
        const inp = e.querySelector('input, textarea');
        if (inp && role !== 'CommandButton' && role !== 'Button') {
          c.value = inp.type === 'password' ? '' : inp.value;
          if (inp.type === 'password') c.password = true;  // masked by its kind, whatever its name
          if (inp.readOnly || inp.disabled) c.readonly = true;
          const l = labelOf(e); if (l) c.label = l;
        } else c.text = text(e);
        if (/^(CommandButton|Button|MenuItemButton)$/.test(role) && !enabled(e)) c.disabled = true;
        if (name === 'error') { const cs = getComputedStyle(e); c.bg = cs.backgroundColor; c.fg = cs.color; }
        controls.push(c);
      }
      return {caption: hdr ? text(hdr) : '', controls};
    }
  }
  return {error: 'unknown op ' + op};
})
