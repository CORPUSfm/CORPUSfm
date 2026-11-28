// Layout view (packet 1478): the selected layout drawn in LAYOUT MODE from its own retained source and
// its own exactly-referenced theme. Built in the browser, for one layout, only while the Layout tab is
// open — nothing here is precomputed at export or written into appData.
//
// Geometry, as measured on real exports (PTLP, DBTC, CMP):
//   - a top-level object's Bounds are layout-absolute;
//   - a nested object's Bounds are local to its parent object's origin;
//   - a PopoverPanel is NOT local to its Popover Button: it sits beside the button in the button's own
//     (parent) frame, so its position is shown as inferred.
// Style: theme `<class>:normal .self`, then the custom style `<class>.<name>:normal .self` from the
// SAME theme, then the object's own LocalCSS `self[.<name>]:normal .self`. Only whitelisted, parsed
// values ever reach the drawing; everything else is kept as source text and labelled.

var _cfmLdScene = { key: '', scene: null };
var CFM_LD_MAX_SPAN = 40000;   // the one selected layout's scene
// Types whose caption is a field name, and types whose caption is their own text (layout-mode captions).
var CFM_LD_FIELD_TYPES = new Set(['Edit Box', 'Concealed Edit Box', 'Drop-down List', 'Pop-up Menu', 'Checkbox Set',
  'Radio Button Set', 'Drop-down Calendar', 'Container']);
var CFM_LD_LABEL_TYPES = new Set(['Text', 'Button', 'Popover Button']);
var CFM_LD_OBJECT_TAGS = new Set(['LayoutObject', 'LayoutObjectReference', 'TableViewLayoutObject']);

// Object type → theme class, measured from custom-style names resolving in each layout's own theme.
// First entry is the class whose base rule applies; later entries are also searched for custom styles.
// Types absent here (Group, Grouped Button, Chart, a Slide Control's Panel, …) have no proven class.
var CFM_LD_TYPE_CLASS = {
  'Edit Box': ['edit_box'], 'Concealed Edit Box': ['edit_box'], 'Drop-down Calendar': ['edit_box', 'calendar'],
  'Drop-down List': ['drop_down', 'edit_box'], 'Pop-up Menu': ['pop_up'], 'Checkbox Set': ['checkbox_set'],
  'Radio Button Set': ['radio_set'], 'Text': ['text_box'], 'Button': ['button'], 'Popover Button': ['button'],
  'Button Bar': ['button_bar'], 'Portal': ['portal'], 'Tab Control': ['tab_control'], 'Slide Control': ['dot_control'],
  'PopoverPanel': ['popover'], 'Container': ['container'], 'Graphic': ['graphics'], 'Line': ['line'],
  'Rectangle': ['shape'], 'Rounded Rectangle': ['shape'], 'Oval': ['shape'], 'Web Viewer': ['web_viewer']
};
// Part type → theme class, as the theme CSS names them.
var CFM_LD_PART_CLASS = {
  'Top Navigation': 'top_nav_part', 'Title Header': 'title_header', 'Header': 'header',
  'Leading Grand Summary': 'leading_grand_summary', 'Leading Sub-summary': 'leading_sub_summary', 'Body': 'body',
  'Trailing Sub-summary': 'trailing_sub_summary', 'Trailing Grand Summary': 'trailing_grand_summary',
  'Footer': 'footer', 'Title Footer': 'title_footer', 'Bottom Navigation': 'bottom_nav_part'
};

function _ldChildEls(el, tag) {
  var out = [];
  for (var c = el.firstElementChild; c; c = c.nextElementSibling) if (c.tagName === tag) out.push(c);
  return out;
}
function _ldChild(el, tag) { return _ldChildEls(el, tag)[0] || null; }

// Nearest nested objects of `el` (descends through wrapper elements, stops at the first object).
function _ldNestedObjects(el) {
  var out = [];
  (function walk(e) {
    for (var c = e.firstElementChild; c; c = c.nextElementSibling) {
      if (CFM_LD_OBJECT_TAGS.has(c.tagName)) out.push(c);
      else walk(c);
    }
  })(el);
  return out;
}

// An element of this object's OWN subtree (nested objects pruned), breadth-first.
function _ldOwn(el, tag) {
  var q = [el];
  while (q.length) {
    var e = q.shift();
    for (var c = e.firstElementChild; c; c = c.nextElementSibling) {
      if (CFM_LD_OBJECT_TAGS.has(c.tagName)) continue;
      if (c.tagName === tag) return c;
      q.push(c);
    }
  }
  return null;
}

// ── CSS: parse to text, interpret only a whitelist ──────────────────────────────────────────────

function cfmCssRules(text) {
  var out = [];
  var src = String(text || '').replace(/\/\*[\s\S]*?\*\//g, '');
  var re = /([^{}]+)\{([^{}]*)\}/g, m;
  while ((m = re.exec(src))) {
    var decls = [];
    _ldSplitDecls(m[2]).forEach(function (d) {
      var i = d.indexOf(':');
      if (i < 0) return;
      var prop = d.slice(0, i).trim().toLowerCase(), raw = d.slice(i + 1).trim();
      if (prop) decls.push({ prop: prop, raw: raw });
    });
    out.push({ selector: m[1].trim().replace(/\s+/g, ' '), decls: decls });
  }
  return out;
}

// Declarations split on `;` outside parentheses: FileMaker writes
// `-fm-font-family(arial,sans-serif,arial;sans-serif)` with a semicolon inside the function.
function _ldSplitDecls(body) {
  var out = [], depth = 0, start = 0;
  for (var i = 0; i < body.length; i++) {
    var ch = body.charAt(i);
    if (ch === '(') depth++;
    else if (ch === ')') depth = Math.max(0, depth - 1);
    else if (ch === ';' && depth === 0) { out.push(body.slice(start, i)); start = i + 1; }
  }
  out.push(body.slice(start));
  return out;
}

// A complete decimal number or nothing: "1.2.3", "10junk", "" and exponents are not positions.
var _LD_NUM_RE = /^-?(?:\d+(?:\.\d+)?|\.\d+)$/;
function _ldNum(s) {
  var v = String(s === null || s === undefined ? '' : s).trim();
  if (!_LD_NUM_RE.test(v)) return null;
  var n = Number(v);
  return isFinite(n) ? n : null;
}
function _ldInt(s) {
  var v = String(s === null || s === undefined ? '' : s).trim();
  return /^-?\d+$/.test(v) ? Number(v) : null;
}

// rgba(r%,g%,b%,a) / rgba(r,g,b,a) / rgb(...) / transparent → {r,g,b,a}; anything else → null.
function cfmCssColor(raw) {
  var v = String(raw || '').trim().toLowerCase();
  if (v === 'transparent') return { r: 0, g: 0, b: 0, a: 0 };
  var N = '(\\d+(?:\\.\\d+)?|\\.\\d+)';
  var m = new RegExp('^rgba?\\(\\s*' + N + '(%?)\\s*,\\s*' + N + '(%?)\\s*,\\s*' + N + '(%?)\\s*(?:,\\s*' + N + '\\s*)?\\)$').exec(v);
  if (!m) return null;
  function ch(n, pct) { n = Number(n); if (!isFinite(n)) return null; return Math.max(0, Math.min(255, Math.round(pct ? n * 255 / 100 : n))); }
  var r = ch(m[1], m[2]), g = ch(m[3], m[4]), b = ch(m[5], m[6]);
  var a = m[7] === undefined ? 1 : Number(m[7]);
  if (r === null || g === null || b === null || !isFinite(a)) return null;
  return { r: r, g: g, b: b, a: Math.max(0, Math.min(1, a)) };
}
function cfmCssColorText(c) {
  return c ? 'rgba(' + c.r + ',' + c.g + ',' + c.b + ',' + (Math.round(c.a * 1000) / 1000) + ')' : '';
}

// Lengths in pt only: layout Bounds are points, so one pt is one drawing unit. Other units (px, %, em,
// "line") have no proven mapping here and stay raw.
function _ldPt(raw) {
  var v = String(raw || '').trim().toLowerCase();
  if (v === '0') return 0;
  var m = /^(.*)pt$/.exec(v);
  return m ? _ldNum(m[1]) : null;
}

// Font names as the source gives them — `-fm-font-family(a,b;c)` or a plain list — used only as LOCAL
// font candidates for the browser (no @font-face, no url, nothing fetched). The arguments' platform
// meaning is not documented, so every name is kept in source order. Any name outside a plain-name
// alphabet rejects the whole value, which then stays source text.
var _LD_FONT_NAME_RE = /^[A-Za-z0-9][A-Za-z0-9 _.\-]{0,63}$/;
var _LD_GENERIC_FONTS = ['serif', 'sans-serif', 'monospace', 'cursive', 'fantasy', 'system-ui'];
function cfmFontFamilies(raw) {
  var v = String(raw || '').trim(), m = /^-fm-font-family\(([^()]*)\)$/i.exec(v);
  var inner = m ? m[1] : v;
  if (!inner || /[()]/.test(inner)) return null;
  var names = [], seen = new Set();
  var parts = inner.split(/[,;]/);
  for (var i = 0; i < parts.length; i++) {
    var n = parts[i].trim(), q = /^(["'])(.*)\1$/.exec(n);
    if (q) n = q[2].trim();
    if (!n) continue;
    if (!_LD_FONT_NAME_RE.test(n)) return null;
    if (seen.has(n.toLowerCase())) continue;
    seen.add(n.toLowerCase()); names.push(n);
  }
  return names.length && names.length <= 8 ? names : null;
}
// CSS text for a validated name list: quoted names, then a generic fallback.
function cfmFontCss(names) {
  var out = [], generic = false;
  (names || []).forEach(function (n) {
    if (_LD_GENERIC_FONTS.indexOf(n.toLowerCase()) >= 0) { out.push(n.toLowerCase()); generic = true; }
    else if (_LD_FONT_NAME_RE.test(n)) out.push("'" + n + "'");
  });
  if (!generic) out.push('sans-serif');
  return out.join(', ');
}

var _LD_ENUMS = {
  'text-align': ['left', 'center', 'right'],
  // FileMaker's text vertical alignment (PTLP 26/41/4, CMP 17/2391/10 top/center/bottom).
  '-fm-text-vertical-align': ['top', 'center', 'bottom'],
  // Standard CSS vertical-align is a different property (inline / table-cell alignment, CSS 2 §10.8); real
  // exports carry it only as `baseline` (CMP 12), beside the FileMaker property. Its top/center/bottom is a
  // compatibility fallback used only when no FileMaker property is declared (see _ldTextVAlign).
  'vertical-align': ['top', 'center', 'bottom'],
  'font-style': ['normal', 'italic'],
  'font-weight': ['normal', 'bold', '100', '200', '300', '400', '500', '600', '700', '800', '900'],
  'border-style': ['none', 'solid', 'dashed', 'dotted']
};

// One declaration → {value, kind} when understood; null when kept as source only.
function cfmCssValue(prop, raw) {
  var v = String(raw || '').trim();
  if (prop === 'background-color' || prop === 'color' || /^border-(top|right|bottom|left)-color$/.test(prop)) {
    var c = cfmCssColor(v);
    return c ? { value: c, kind: 'color' } : null;
  }
  if (prop === '-fm-icon-color') {
    var ic = cfmCssColor(v);
    return ic ? { value: ic, kind: 'color' } : null;
  }
  if (prop === '-fm-icon-padding') {
    if (v === '0') return { value: { n: 0, unit: 'pt' }, kind: 'len' };
    var lm = /^(\d+(?:\.\d+)?|\.\d+)(pt|em)$/.exec(v.toLowerCase());
    return lm ? { value: { n: Number(lm[1]), unit: lm[2] }, kind: 'len' } : null;
  }
  if (prop === 'font-family') {
    var names = cfmFontFamilies(v);
    return names ? { value: names, kind: 'font' } : null;
  }
  if (/^border-(top|right|bottom|left)-width$/.test(prop) || /^padding-(top|right|bottom|left)$/.test(prop) || prop === 'font-size') {
    var n = _ldPt(v);
    return n === null || n < 0 ? null : { value: n, kind: 'pt' };
  }
  if (/^border-(top|bottom)-(left|right)-radius$/.test(prop)) {
    var parts = v.split(/\s+/), a = _ldPt(parts[0]), b = parts[1] === undefined ? a : _ldPt(parts[1]);
    return a === null || b === null || a < 0 ? null : { value: Math.min(a, b), kind: 'pt' };
  }
  if (/^border-(top|right|bottom|left)-style$/.test(prop)) {
    return _LD_ENUMS['border-style'].indexOf(v.toLowerCase()) >= 0 ? { value: v.toLowerCase(), kind: 'enum' } : null;
  }
  if (_LD_ENUMS[prop]) return _LD_ENUMS[prop].indexOf(v.toLowerCase()) >= 0 ? { value: v.toLowerCase(), kind: 'enum' } : null;
  if (prop === 'background-image' && v.toLowerCase() === 'none') return { value: 'none', kind: 'enum' };
  return null;
}

// ── Theme identity ─────────────────────────────────────────────────────────────────────────────

var _cfmLdThemeCache = new Map();   // per page: theme source text → parsed theme (never in appData)

function _ldParseTheme(xml) {
  if (_cfmLdThemeCache.has(xml)) return _cfmLdThemeCache.get(xml);
  var t = null;
  try {
    var doc = new DOMParser().parseFromString(xml, 'application/xml');
    var el = doc.documentElement;
    if (el && el.tagName === 'Theme' && !doc.getElementsByTagName('parsererror').length) {
      var css = _ldChild(el, 'CSS'), uuid = _ldChild(el, 'UUID');
      var rules = cfmCssRules(css ? css.textContent : ''), index = new Map();
      rules.forEach(function (r) { index.set(r.selector, (index.get(r.selector) || []).concat(r.decls)); });
      // Named styles this theme defines: `<class>.<name>` from ANY of its rules. FileMaker writes only the
      // rules that differ from the class, so a real style may have no `:normal .self` rule at all.
      var styles = new Set();
      rules.forEach(function (r) {
        var m = /^([a-z_]+)\.([^\s:.]+)(?::|\s|$)/.exec(r.selector);
        if (m) styles.add(m[1] + '.' + m[2]);
      });
      t = { id: el.getAttribute('id') || '', name: el.getAttribute('name') || '',
            uuid: uuid ? (uuid.textContent || '').trim() : '', display: el.getAttribute('Display') || '',
            rules: rules, index: index, styles: styles };
    }
  } catch (e) { t = null; }
  _cfmLdThemeCache.set(xml, t);
  return t;
}

// The layout's theme by EXACT identity: name, plus id and UUID whenever the reference carries them.
function cfmLayoutTheme(refEl, themeXmls) {
  if (!refEl) return { status: 'none', theme: null, ref: null,
    msg: 'This layout’s source carries no theme reference. Theme values are unknown; its own local styling is still shown.' };
  var ref = { id: refEl.getAttribute('id') || '', name: refEl.getAttribute('name') || '',
              uuid: refEl.getAttribute('UUID') || '', display: refEl.getAttribute('Display') || '' };
  if (!ref.name && !ref.id && !ref.uuid) return { status: 'unresolved', theme: null, ref: ref,
    msg: 'The theme reference is empty. Theme values are unknown; its own local styling is still shown.' };
  var hits = [];
  (themeXmls || []).forEach(function (x) {
    var t = _ldParseTheme(x);
    if (!t) return;
    // Every identity part the reference supplies must match exactly; an unsupplied part is not required.
    if (ref.name && t.name !== ref.name) return;
    if (ref.id && t.id !== ref.id) return;
    if (ref.uuid && t.uuid !== ref.uuid) return;
    hits.push(t);
  });
  var label = ref.display || ref.name || ref.id;
  if (hits.length === 1) return { status: 'resolved', theme: hits[0], ref: ref, basis: ref.uuid ? 'uuid' : ref.id ? 'id' : 'name',
    msg: 'Theme “' + (hits[0].display || label) + '” (id ' + (hits[0].id || '?') + ') — this layout’s own reference' +
      (ref.uuid || ref.id ? '.' : ', matched by name only: the reference carries no id or UUID, so it is not linked under References.') };
  if (!hits.length) return { status: 'missing', theme: null, ref: ref,
    msg: 'The referenced theme “' + label + '” is not among this file’s retained themes. Theme values are unknown; local styling is still shown.' };
  return { status: 'ambiguous', theme: null, ref: ref,
    msg: 'More than one retained theme matches “' + label + '”. Theme values are left unknown rather than guessed.' };
}

// ── Style resolution ───────────────────────────────────────────────────────────────────────────

// Local declarations drawn: `self:normal .self`, and `self.<NAME>:normal .self` only where NAME is this
// LocalCSS's own name. A differently named rule is not merged — it stays listed as source.
function cfmLocalRuleApplies(selector, lcName, part) {
  var sub = ':normal .' + (part || 'self');
  if (selector === 'self' + sub) return true;
  return !!lcName && selector === 'self.' + lcName + sub;
}

// Layers for one element: theme base, theme custom style, local. Values resolve last-wins; a value whose
// theme layer could not be established stays unknown instead of falling back to some other theme.
// `part`: the sub-part whose `:normal` rules are read — 'self' (the object) or e.g. 'icon'. A named style
// with no rule for a sub-part leaves that sub-part to the class rule (no override), not unknown.
// `state` (optional): a FileMaker state. Within each layer the states apply as a known chain — normal,
// then checked under checkedfocus, then the state itself — with nothing else mixed in (hover never
// joins focus or checked).
var CFM_LD_STATE_CHAIN = { normal: ['normal'], hover: ['normal', 'hover'], focus: ['normal', 'focus'],
  checked: ['normal', 'checked'], checkedfocus: ['normal', 'checked', 'checkedfocus'] };
function _ldResolve(theme, classes, localCssEl, part, state) {
  part = part || 'self';
  var sub = ':normal .' + part, states = CFM_LD_STATE_CHAIN[state || 'normal'] || ['normal'];
  var layers = [], notes = [], themeKnown = !!theme;
  var lcType = localCssEl ? localCssEl.getAttribute('type') || '' : '';
  var lcName = localCssEl ? localCssEl.getAttribute('name') || '' : '';
  var lcDisplay = localCssEl ? localCssEl.getAttribute('displayName') || '' : '';
  var base = classes && classes[0];
  if (!theme) notes.push('theme unknown');
  else if (!base) { themeKnown = false; notes.push('no proven theme class for this object type'); }
  else {
    states.forEach(function (st) {
      var sel = base + ':' + st + ' .' + part;
      if (st === 'normal' || theme.index.has(sel)) layers.push({ source: 'theme', selector: sel, decls: theme.index.get(sel) || [] });
    });
    // A named LocalCSS refers to a style of its own class in THIS theme, whatever its type attribute
    // says (older exports carry no type); never looked up in any other theme. The style is KNOWN when the
    // theme has any rule for `<class>.<name>` for one of the classes; then each state of this part is looked up
    // on its own (a style may define, say, only `:checked .tab`). An unknown style leaves values unknown.
    // An ObjectCustomStyle names the object's OWN instance style, not a theme style: the class base above
    // stands and its own `self.<name>` rules (below) apply; it is never looked up in the theme. (PTLP: every
    // named ThemeCustomStyle exists in its layout's theme; no named ObjectCustomStyle does.) An untyped name
    // (older exports) keeps the theme lookup.
    if (lcName && lcType !== 'ObjectCustomStyle') {
      var styleKnown = classes.some(function (c) { return theme.styles.has(c + '.' + lcName); });
      if (!styleKnown) { themeKnown = false; notes.push('style “' + (lcDisplay || lcName) + '” has no rule for this class in this layout’s theme'); }
      else states.forEach(function (st) {
        for (var i = 0; i < classes.length; i++) {
          var csel = classes[i] + '.' + lcName + ':' + st + ' .' + part;
          if (theme.index.has(csel)) { layers.push({ source: 'theme style', selector: csel, decls: theme.index.get(csel) }); break; }
        }
      });
    }
  }
  var localRules = localCssEl ? cfmCssRules(localCssEl.textContent) : [];
  states.forEach(function (st) {
    localRules.forEach(function (r) {
      var ok = st === 'normal' ? cfmLocalRuleApplies(r.selector, lcName, part)
        : r.selector === 'self:' + st + ' .' + part || (!!lcName && r.selector === 'self.' + lcName + ':' + st + ' .' + part);
      if (ok && r.decls.length) layers.push({ source: 'local', selector: r.selector, decls: r.decls });
    });
  });
  var props = {}, kept = [];
  var declared = new Set();
  layers.forEach(function (L) {
    L.decls.forEach(function (d) {
      declared.add(d.prop);
      var pv = cfmCssValue(d.prop, d.raw);
      if (pv) props[d.prop] = { value: pv.value, kind: pv.kind, raw: d.raw, source: L.source, selector: L.selector };
      else {
        // Overridden by a value this view does not interpret: the earlier value no longer holds.
        delete props[d.prop];
        kept.push({ prop: d.prop, raw: d.raw, source: L.source, selector: L.selector });
      }
    });
  });
  // When the theme layer is unknown, a property is known only if a LOCAL declaration supplies it.
  if (!themeKnown) Object.keys(props).forEach(function (k) { if (props[k].source !== 'local') delete props[k]; });
  var textVAlign = _ldTextVAlign(props, declared);
  return { props: props, kept: kept, layers: layers, themeKnown: themeKnown, notes: notes, textVAlign: textVAlign,
           styleName: lcDisplay || lcName, localRules: localRules,
           localType: lcType, localName: lcName };
}

// The text block's vertical alignment. FileMaker's own property decides whenever it is declared anywhere
// in the applicable cascade — its last value, or unknown (top) when that value is not one we read; the
// standard property never clears or overrides it. Only with no FileMaker property declared is the
// standard top/center/bottom used, as a compatibility fallback, not as CSS vertical-align semantics.
function _ldTextVAlign(props, declared) {
  var fm = '-fm-text-vertical-align';
  if (declared.has(fm)) return props[fm] ? Object.assign({ name: fm }, props[fm]) : null;
  return props['vertical-align'] ? Object.assign({ name: 'vertical-align', fallback: true }, props['vertical-align']) : null;
}

// Repeating-field display, from the object's own Field: FieldReference@repetition is the first repetition
// shown, Display@show the count, its sign the orientation (negative = horizontal). Bounds hold the WHOLE
// control, so cells divide it. Measured only with a first repetition of 1; any other start is unverified
// and is not split.
var CFM_LD_MAX_REP_CELLS = 100;
function _ldRepetition(e) {
  var f = _ldChild(e, 'Field');
  if (!f) return null;
  var fr = _ldChild(f, 'FieldReference'), di = _ldChild(f, 'Display');
  var first = fr ? _ldInt(fr.getAttribute('repetition')) : null;
  var showRaw = di ? di.getAttribute('show') : null, show = _ldInt(showRaw);
  if (show === null || Math.abs(show) <= 1) return null;
  var count = Math.abs(show);
  var r = { first: first, show: showRaw, count: count, orient: show < 0 ? 'horizontal' : 'vertical',
            verified: first === 1, expanded: first === 1 && count <= CFM_LD_MAX_REP_CELLS };
  if (r.verified && !r.expanded) {
    r.note = 'Repetition display show=' + showRaw + ': ' + count + ' repetitions are more than this view expands (' +
      CFM_LD_MAX_REP_CELLS + '), so the whole control is drawn undivided.';
    return r;
  }
  r.note = r.verified
    ? 'Repetitions ' + first + '\u2013' + (first + r.count - 1) + ', ' + r.orient + ' (Bounds are the whole control, divided into cells).'
    : 'Repetition display show=' + showRaw + ' with first repetition ' + (fr ? fr.getAttribute('repetition') : 'absent') +
      ': the range and cell geometry are unverified, so the whole control is drawn undivided.';
  return r;
}

function _ldRepCells(o) {
  var r = o.rep, a = o.abs;
  if (!r || !r.expanded || !a) return null;
  var out = [], n = r.count;
  for (var i = 0; i < n; i++) {
    if (r.orient === 'horizontal') {
      var w = (a.right - a.left) / n;
      out.push({ rep: r.first + i, top: a.top, bottom: a.bottom, left: a.left + i * w, right: a.left + (i + 1) * w });
    } else {
      var h = (a.bottom - a.top) / n;
      out.push({ rep: r.first + i, left: a.left, right: a.right, top: a.top + i * h, bottom: a.top + (i + 1) * h });
    }
  }
  return out;
}

// ── Literal text and images: the object's OWN source only ──────────────────────────────────────

// Where an object's own literal text lives, as measured in PTLP (FM 26.1.1) and CMP (FM 22.0.7):
// Text → Text, Button → Button/Label/Text, Popover Button → PopoverButton/Label/Text.
var CFM_LD_TEXT_PATH = { 'Text': ['Text'], 'Button': ['Button', 'Label', 'Text'],
  'Popover Button': ['PopoverButton', 'Label', 'Text'] };
var CFM_LD_RUN_END = 4294967295;   // CharacterStyle End meaning "to the end of the text"

function _ldPathEl(e, path) {
  var c = e;
  for (var i = 0; c && i < path.length; i++) c = _ldChild(c, path[i]);
  return c;
}

// One run's own style, from FontStyle/FontReference. Interpreted, and only these: `size` when present
// (a pt size), bold when mask bit 16 is set (face bit 256), italic when mask bit 32 is set (face bit
// 512) — triangulated against runs whose FontReference names a Bold / Italic face in PTLP and CMP —
// and the FontReference names as local font candidates. Every other bit stays source only.
function _ldRunStyle(cs) {
  var st = _ldChild(cs, 'Style'), fs = st && _ldChild(st, 'FontStyle'), fr = st && _ldChild(st, 'FontReference');
  var r = { size: null, bold: null, italic: null, family: null, raw: '' };
  var raw = [];
  if (fs) {
    var mask = _ldInt(fs.getAttribute('mask')), face = _ldInt(fs.getAttribute('face'));
    var size = _ldNum(fs.getAttribute('size'));
    if (size !== null && size > 0) r.size = size;
    if (mask !== null && face !== null) {
      if (mask & 16) r.bold = !!(face & 256);
      if (mask & 32) r.italic = !!(face & 512);
    } else if (mask !== null) {
      if (mask & 16) r.bold = false;
      if (mask & 32) r.italic = false;
    }
    Array.prototype.forEach.call(fs.attributes, function (a) { raw.push(a.name + '=' + a.value); });
  }
  if (fr) {
    var names = [];
    [fr.getAttribute('name'), fr.getAttribute('postscriptName')].forEach(function (n) {
      var v = cfmFontFamilies(n || '');
      if (v) v.forEach(function (x) { if (names.indexOf(x) < 0) names.push(x); });
    });
    if (names.length) r.family = names;
    raw.push('font ' + JSON.stringify(fr.getAttribute('name') || '') + ' / ' + JSON.stringify(fr.getAttribute('postscriptName') || ''));
  }
  r.raw = raw.join(' ');
  return r;
}

// Runs are applied only when EVERY run's own <Text> equals Data[Start:End] (end exclusive) under one
// indexing. UTF-16 and code-point indexing coincide without astral characters. With them, the runs apply
// when exactly one reading fits, or both fit to the SAME ranges (e.g. a run before the first astral
// character); two fits to different ranges show the complete text plain and say why.
function _ldRuns(text, csEls, notes) {
  var hasAstral = /[\uD800-\uDBFF][\uDC00-\uDFFF]/.test(text);
  var cps = hasAstral ? Array.from(text) : null;
  var cpOffset = null;
  if (hasAstral) {
    cpOffset = [0];
    cps.forEach(function (ch) { cpOffset.push(cpOffset[cpOffset.length - 1] + ch.length); });
  }
  var specs = csEls.map(function (cs) {
    var t = _ldChild(cs, 'Text');
    return { start: _ldInt(cs.getAttribute('Start')), end: _ldInt(cs.getAttribute('End')),
             own: t ? t.textContent : null, style: _ldRunStyle(cs) };
  });
  function fit(mode) {
    var len = mode === 'cp' ? cps.length : text.length, out = [], prev = 0;
    for (var i = 0; i < specs.length; i++) {
      var sp = specs[i];
      if (sp.start === null || sp.end === null || sp.own === null) return null;
      var e = sp.end === CFM_LD_RUN_END ? len : sp.end;
      if (sp.start < prev || e < sp.start || e > len) return null;
      var a = mode === 'cp' ? cpOffset[sp.start] : sp.start, b = mode === 'cp' ? cpOffset[e] : e;
      if (text.slice(a, b) !== sp.own) return null;
      out.push({ a: a, b: b, style: sp.style });
      prev = e;
    }
    return out;
  }
  var u = fit('u16'), c = hasAstral ? fit('cp') : null;
  if (u && c && u.every(function (r, i) { return r.a === c[i].a && r.b === c[i].b; })) return u;
  if (u && !c) return u;
  if (c && !u) return c;
  notes.push(hasAstral && u && c
    ? 'Its ' + specs.length + ' character style run(s) fit two different index readings, so none is applied; the complete text is shown plain.'
    : 'Its ' + specs.length + ' character style run(s) do not match their own text in the source, so none is applied; the complete text is shown plain.');
  return [];
}

// The object's own literal text: complete, multi-line, with verified runs. A calculated text is never
// evaluated and draws nothing; its source stays inspectable.
function cfmLayoutText(e, type) {
  var path = CFM_LD_TEXT_PATH[type];
  var t = path ? _ldPathEl(e, path) : null;
  if (!t) {
    var lab = path && path.length > 1 ? _ldPathEl(e, path.slice(0, -1)) : null;
    var lc = lab && _ldChild(lab, 'Calculation');
    if (!lc) return null;
    // A label calculation that is ONLY a plain quoted string literal (FileMaker wraps constant button
    // labels this way) is shown as that string, decoded without evaluating anything — the same strict
    // rule as tab labels. Any other calculation is not evaluated and draws no text.
    var ct = _ldChild(lc, 'Text'), src = ct ? ct.textContent.trim() : '', lit = _LD_LITERAL_RE.exec(src);
    if (lit) return { text: lit[1], runs: [], calc: false, literal: true, runCount: 0,
      notes: ['Its label is a literal calculation ' + src + ', decoded without evaluation.'] };
    return { text: '', runs: [], calc: true, labelCalc: true, runCount: 0,
      notes: ['Its label is a calculation: not evaluated; an inert “Calculation” placeholder is drawn.'] };
  }
  var st = _ldChild(t, 'StyledText'), d = st && _ldChild(st, 'Data');
  var out = { text: d ? d.textContent : '', runs: [], notes: [], calc: !!_ldChild(t, 'Calculation'), runCount: 0 };
  if (out.calc && type !== 'Text') {
    out.labelCalc = true;
    out.notes.push('Its label is a calculation: not evaluated; an inert “Calculation” placeholder is drawn.');
  } else if (out.calc) out.notes.push('Its text is a calculation: not evaluated, and no text is drawn for it.');
  var list = st && _ldChild(st, 'CharacterStyleList');
  var cs = list ? _ldChildEls(list, 'CharacterStyle') : [];
  out.runCount = cs.length;
  if (cs.length && out.text) out.runs = _ldRuns(out.text, cs, out.notes);
  return out;
}

// The object's OWN image sites, nested objects pruned: every BinaryData in document order (`k`, the same
// numbering the Objects tab uses for inline images), its role from its holder (Graphic → graphic,
// IconData → icon, anything else → listed, not drawn), and a catalog reference or its own streams.
function cfmLayoutImages(e) {
  var out = [], inlineK = 0;
  (function walk(el) {
    for (var c = el.firstElementChild; c; c = c.nextElementSibling) {
      if (CFM_LD_OBJECT_TAGS.has(c.tagName)) continue;
      if (c.tagName !== 'BinaryData') { walk(c); continue; }
      var ref = _ldChild(c, 'LibraryReference'), list = _ldChild(c, 'StreamList');
      var role = el.tagName === 'Graphic' ? 'graphic' : el.tagName === 'IconData' ? 'icon' : '';
      var site = { role: role, holder: el.tagName, el: c, inline: !ref && !!list, k: 0,
                   ref: ref ? { id: ref.getAttribute('id') || '', key: ref.getAttribute('key') || '' } : null,
                   iconSize: role === 'icon' ? _ldNum(el.getAttribute('size')) : null,
                   iconType: role === 'icon' ? el.getAttribute('type') : null };
      if (site.inline) site.k = ++inlineK;
      out.push(site);
    }
  })(e);
  return out;
}

// ── Button content: FileMaker's displayType for a button / popover button / bar segment ──────────
// FM 19 DDR grammar (ButtonObj / PopoverButtonObj): 0 text only, 1 icon only, 2 icon above, 3 icon below,
// 4 icon left, 5 icon right — the IconData@type of SaveAsXML (type 4 = icon left matches a FileMaker
// layout-mode screenshot; type 0 never carries icon data in PTLP or CMP). Other values: not interpreted.
var CFM_LD_ICON_LAYOUT = { 0: 'text only', 1: 'icon only', 2: 'icon above the label', 3: 'icon below the label',
  4: 'icon left of the label', 5: 'icon right of the label' };
function _ldIconSetup(o, theme, e) {
  var site = (o.images || []).find(function (i) { return i.role === 'icon'; });
  var holder = _ldOwn(e, 'IconData');
  var t = holder ? _ldInt(holder.getAttribute('type')) : null;
  o.iconLayout = t;
  o.iconStyle = holder || site ? _ldResolve(theme, o.classes, _ldChild(e, 'LocalCSS'), 'icon') : null;
}
function cfmIconTint(o) {
  var c = o && o.iconStyle && o.iconStyle.props['-fm-icon-color'];
  return c ? cfmCssColorText(c.value) : '';
}

// ── Tab control headers (view only) ─────────────────────────────────────────────────────────────
// Drawn only for a shape the source states completely: TabControl@Location "0" (tabs on top, matching a
// FileMaker layout-mode screenshot of DVA.EXA.Example1), a numeric TabControl@height, and per Panel a
// numeric TabPanel@absolute and @size (FileMaker's own exported header frame, used as is — no width mode
// or label measuring). A label is shown only when TabPanel/Calculation/Text is a plain quoted literal;
// anything else is a calculation, not evaluated. Header box: tab_panel `.tab` per state; label: the
// TabControl's own text style, padded by `.tab_inner_border` (em of that font); the shown panel's body:
// its `.self` in the `checked` state, below the header strip only.
var CFM_LD_TAB_STATES = ['normal', 'hover', 'focus', 'checked', 'checkedfocus'];
var _LD_LITERAL_RE = /^"([^"\\\u00b6\r\n]*)"$/;
function _ldPadding(style, fontPt) {
  var out = {};
  style.layers.forEach(function (L) {
    if (!style.themeKnown && L.source !== 'local') return;   // an unknown theme layer lends nothing
    L.decls.forEach(function (d) {
      var m = /^padding-(top|right|bottom|left)$/.exec(d.prop);
      if (!m) return;
      var v = String(d.raw).trim().toLowerCase(), n = v === '0' ? { n: 0, u: 'pt' } : null;
      var lm = /^(\d+(?:\.\d+)?|\.\d+)(pt|em)$/.exec(v);
      if (lm) n = { n: Number(lm[1]), u: lm[2] };
      var val = !n ? null : n.u === 'pt' ? n.n : fontPt ? n.n * fontPt : null;
      out[m[1]] = val !== null && isFinite(val) && val < 10000 ? val : null;   // anything else stays unknown
    });
  });
  return out;
}
function _ldTabFill(style) {
  var bg = _ldP(style, 'background-color'), sides = ['top', 'right', 'bottom', 'left'];
  var c0 = _ldP(style, 'border-top-color'), w0 = _ldP(style, 'border-top-width'), s0 = _ldP(style, 'border-top-style');
  var uniform = sides.every(function (k) {
    var c = _ldP(style, 'border-' + k + '-color');
    return c && c0 && cfmCssColorText(c) === cfmCssColorText(c0) && _ldP(style, 'border-' + k + '-width') === w0 && _ldP(style, 'border-' + k + '-style') === s0;
  });
  return { bg: bg ? cfmCssColorText(bg) : '', bd: uniform && w0 && s0 === 'solid' && c0.a ? cfmCssColorText(c0) : '', bw: uniform && s0 === 'solid' ? w0 : 0 };
}
function cfmLayoutTabs(o, el, objects, all, theme) {
  var tc = _ldChild(el, 'TabControl');
  var res = { ok: false, note: '', headers: [], height: null, location: tc ? tc.getAttribute('Location') : null };
  if (!tc) { res.note = 'No TabControl element in the source: no headers are drawn.'; return res; }
  var h = _ldNum(tc.getAttribute('height'));
  res.height = h;
  if (res.location !== '0' || h === null || h <= 0) {
    res.note = 'Tab headers are not drawn: Location ' + JSON.stringify(res.location) + ' and height ' + JSON.stringify(tc.getAttribute('height')) +
      ' are not a shape this view reads (tabs on top with a height). Every panel stays listed.';
    return res;
  }
  var panels = o.children.map(function (z) { return objects[z]; }).filter(function (p) { return p.type === 'Panel'; });
  // Validate every panel first: one malformed panel means no headers and no side effect on any panel.
  var frames = [];
  for (var i = 0; i < panels.length; i++) {
    var tp = _ldChild(all[panels[i].z], 'TabPanel');
    var abs = tp ? _ldNum(tp.getAttribute('absolute')) : null, size = tp ? _ldNum(tp.getAttribute('size')) : null;
    if (abs === null || size === null || size <= 0) {
      res.note = 'Tab headers are not drawn: panel #' + panels[i].z + ' has no numeric TabPanel absolute/size. Every panel stays listed.';
      return res;
    }
    frames.push({ tp: tp, abs: abs, size: size });
  }
  if (!panels.length) { res.note = 'The tab control has no panels in the source.'; return res; }
  // Label text: the tab control's own font and colour. Its text-align is NOT taken for the label: on
  // DVA.EXA.Example1 the control's `justify` distributes the strip (already resolved into the exported
  // frames) and FileMaker shows each label centred in its frame — the view uses that observed centring,
  // which is a view default, not a source property.
  var notes = [], label = { props: {} };
  ['font-family', 'font-size', 'color', 'font-weight', 'font-style'].forEach(function (k) {
    if (o.style.props[k]) label.props[k] = o.style.props[k];
  });
  label.props['text-align'] = { value: 'center', kind: 'enum', raw: 'center', source: 'view default (tab label centred, as FileMaker shows it)', selector: '' };
  var fontPt = label.props['font-size'] ? label.props['font-size'].value : null;
  var headers = [], bodies = [];
  panels.forEach(function (p, i) {
    var pe = all[p.z], tp = frames[i].tp, abs = frames[i].abs, size = frames[i].size;
    var calc = _ldPathEl(tp, ['Calculation', 'Text']), src = calc ? calc.textContent.trim() : '';
    var lm = _LD_LITERAL_RE.exec(src), lc = _ldChild(pe, 'LocalCSS');
    var fill = {}, inner = {}, pad = {};
    CFM_LD_TAB_STATES.forEach(function (st) {
      fill[st] = _ldTabFill(_ldResolve(theme, ['tab_panel'], lc, 'tab', st));
      inner[st] = _ldPadding(_ldResolve(theme, ['tab_panel'], lc, 'tab_inner_border', st), fontPt);
    });
    // Per label side, the inactive (normal) padding is the floor in every state: a state may add to it,
    // never remove it. The header frame stays the exported one in every state.
    CFM_LD_TAB_STATES.forEach(function (st) {
      pad[st] = {};
      ['top', 'right', 'bottom', 'left'].forEach(function (k) {
        var nv = inner.normal[k], sv = inner[st][k];
        nv = nv === undefined ? null : nv; sv = sv === undefined ? null : sv;
        pad[st][k] = nv === null ? sv : sv === null ? nv : Math.max(nv, sv);
      });
    });
    var unread = [];
    CFM_LD_TAB_STATES.forEach(function (st) {
      _ldResolve(theme, ['tab_panel'], lc, 'tab', st).kept.forEach(function (k) {
        if (k.selector.indexOf(':' + st + ' ') >= 0 || st === 'normal') unread.push(st + ' .tab ' + k.prop + ': ' + k.raw);
      });
    });
    headers.push({ panelZ: p.z, idx: i, absolute: abs, size: size, label: lm ? lm[1] : null, calc: lm ? '' : src, unread: unread,
                   frame: { top: o.abs.top, left: o.abs.left + abs, bottom: o.abs.top + h, right: o.abs.left + abs + size },
                   fill: fill, pad: pad });
    bodies.push({ p: p, body: { top: o.abs.top + h, style: _ldResolve(theme, ['tab_panel'], lc, 'self', 'checked') } });
    if (!lm) notes.push('panel #' + p.z + ' label is a calculation, not evaluated');
  });
  bodies.forEach(function (b) { b.p.tabBody = b.body; });
  if (!fontPt) notes.push('the tab control\u2019s font size is unknown, so em label padding is not applied');
  res.ok = true; res.headers = headers; res.label = label;
  res.note = 'Headers from TabControl height ' + h + ' and each TabPanel absolute/size (FileMaker\u2019s exported frames). ' +
    'Header: tab_panel .tab per state; label: the tab control\u2019s text style with .tab_inner_border padding; shown panel body: .self (checked) below the headers.' +
    (notes.length ? ' ' + notes.join('; ') + '.' : '');
  return res;
}

// ── Badges: what an object's OWN source says it does (nested objects never lend theirs) ───────────
// Object Options bits follow FileMaker's DDR object-flag map (FM 19 DDR grammar,
// https://help-origin.claris.com/archive/fm19/en/pro-db-design-report-xml-grammar/). Its transfer to
// SaveAsXML Options is measured, not assumed: in PTLP (26.1.1) and CMP (22.0.7) 0x4 matches a meaningful
// own Hide, 0x1 an own Condition, 0x100 Hide@findMode="True" (148/148, 165/165) and 0x4000 an own
// Tooltip (372/372); field Options 0x400 ("drop-down icon") occurs only on drop-down lists/calendars.
// Hide and conditional formatting need the bit AND a non-empty formula; a formula with the bit off is
// reported in the inspector, never badged.
var CFM_LD_BADGES = {
  action:  { label: 'Button action', glyph: 'A' },
  script:  { label: 'Runs a script', glyph: 'S' },
  trigger: { label: 'Script trigger', glyph: 'T' },
  hide:    { label: 'Hide condition', glyph: 'H' },
  cond:    { label: 'Conditional formatting', glyph: 'C' },
  holder:  { label: 'Placeholder text', glyph: 'P' },
  quick:   { label: 'Included in Quick Find', glyph: 'Q' },
  up:      { label: 'Slides up', glyph: '' },
  left:    { label: 'Slides left', glyph: '' },
  noprint: { label: 'Does not print', glyph: '' }
};
function _ldOwnAll(el, tag) {
  var out = [];
  (function walk(e) {
    for (var c = e.firstElementChild; c; c = c.nextElementSibling) {
      if (CFM_LD_OBJECT_TAGS.has(c.tagName)) continue;
      if (c.tagName === tag) out.push(c);
      walk(c);
    }
  })(el);
  return out;
}
function _ldFormula(calcParent) {
  var c = calcParent && _ldChild(calcParent, 'Calculation');
  if (!c) return '';
  var t = _ldChild(c, 'Text');
  var own = Array.prototype.filter.call(c.childNodes, function (n) { return n.nodeType === 3 || n.nodeType === 4; })
    .map(function (n) { return n.nodeValue; }).join('');
  return ((t ? t.textContent : own) || '').trim();
}
function _ldRealRef(r) { var id = r && r.getAttribute('id'); return !!id && id !== '0'; }
function _ldShort(s) { s = String(s).replace(/\s+/g, ' '); return s.length > 120 ? s.slice(0, 120) + '…' : s; }

function cfmLayoutBadges(e, type) {
  var out = [], notes = [];
  var optEl = _ldChild(e, 'Options'), opt = optEl ? _ldInt(optEl.textContent) : null;
  var bit = function (b) { return opt !== null && ((opt >>> 0) & b) !== 0; };
  var add = function (key, detail) { out.push({ key: key, label: CFM_LD_BADGES[key].label, glyph: CFM_LD_BADGES[key].glyph, detail: detail }); };

  var hides = _ldOwnAll(e, 'Hide'), hf = hides.map(_ldFormula).filter(Boolean);
  if (hf.length && bit(4)) add('hide', 'Hide object when: ' + _ldShort(hf[0]) + ' — not evaluated' +
    (hides[0].getAttribute('findMode') === 'True' ? '; also applied in Find mode' : '') + '.');
  else if (hf.length) notes.push('A hide formula is in the source, but the object\u2019s Options do not mark a hide condition (bit 0x4), so it is not badged.');

  // A condition counts only when its own Options mark it enabled (bit 0x1, DDR condition flags) and it
  // carries a formula; a disabled or empty condition is listed, never badged.
  var allConds = _ldOwnAll(e, 'Condition'), conds = allConds.filter(function (c) {
    var co = _ldChild(c, 'Options'), cv = co ? _ldInt(co.textContent) : null;
    return cv !== null && ((cv >>> 0) & 1) !== 0 && _ldFormula(c);
  });
  if (conds.length && bit(1)) add('cond', conds.length + ' enabled conditional formatting condition(s), first: ' + _ldShort(_ldFormula(conds[0])) + ' — not evaluated.');
  else if (conds.length) notes.push('Enabled conditional formatting is in the source, but the object\u2019s Options bit 0x1 is off, so it is not badged.');
  if (allConds.length > conds.length) notes.push((allConds.length - conds.length) + ' conditional formatting condition(s) are disabled or empty in the source, so they are not badged.');

  var ph = _ldOwnAll(e, 'Placeholder').map(_ldFormula).filter(Boolean);
  if (ph.length) add('holder', 'Placeholder text formula: ' + _ldShort(ph[0]) + ' — not evaluated.');

  var trig = _ldOwnAll(e, 'ScriptTrigger').filter(function (t) {
    var sr = _ldChild(t, 'ScriptReference');
    return _ldRealRef(sr) && t.getAttribute('enable') !== 'False' && sr.getAttribute('enable') !== 'False'
      && (t.getAttribute('browseMode') === 'True' || t.getAttribute('findMode') === 'True');
  });
  if (trig.length) add('trigger', trig.map(function (t) {
    var sr = _ldChild(t, 'ScriptReference'), modes = [];
    if (t.getAttribute('browseMode') === 'True') modes.push('Browse');
    if (t.getAttribute('findMode') === 'True') modes.push('Find');
    return (t.getAttribute('action') || 'trigger') + ' → “' + (sr.getAttribute('name') || sr.getAttribute('id')) + '” (' + modes.join(', ') + ')';
  }).join('; ') + '.');
  var idle = _ldOwnAll(e, 'ScriptTrigger').length - trig.length;
  if (idle > 0) notes.push(idle + ' script trigger(s) in the source are disabled, name no script, or run in neither Browse nor Find mode, so they are not badged.');

  _ldOwnAll(e, 'action').forEach(function (a) {
    var sr = _ldChild(a, 'ScriptReference'), st = _ldChild(a, 'Step'), calc = _ldFormula(a);
    if (a.getAttribute('enable') === 'False') { notes.push('Its button action is disabled in the source, so it is not badged.'); return; }
    if (_ldRealRef(sr) && sr.getAttribute('enable') !== 'False') add('script', 'Runs script “' + (sr.getAttribute('name') || sr.getAttribute('id')) + '”' +
      (calc ? ' with a parameter or name calculation (not evaluated)' : '') + '.');
    else if (calc && !sr) add('script', 'Runs a script chosen by calculation: ' + _ldShort(calc) + ' — not evaluated.');
    else if (st && st.getAttribute('enable') !== 'False') add('action', 'Button action: ' + (st.getAttribute('name') || 'step ' + (st.getAttribute('id') || '?')) + '.');
    else if (st) notes.push('Its button step is disabled in the source, so it is not badged.');
  });

  if (bit(0x10)) add('up', 'Sliding: slides up when printing (Options 0x10, FileMaker DDR flag map).');
  if (bit(0x20)) add('left', 'Sliding: slides left when printing (Options 0x20, FileMaker DDR flag map).');
  if (bit(0x200)) add('noprint', 'Does not print (Options 0x200, FileMaker DDR flag map).');

  // Quick Find is a per-field-control setting: badged as INCLUDED only for a field control with a real field
  // reference and explicit field Options whose "Disable for Quick Find" bit (0x8000, DDR field-flag map) is
  // off. Missing Options are not assumed on; a disabled one is stated plainly, not badged.
  if (CFM_LD_FIELD_TYPES.has(type) && type !== 'Container') {
    var f = _ldChild(e, 'Field'), fr = f && _ldChild(f, 'FieldReference'), fo = f && _ldChild(f, 'Options');
    var fv = fo ? _ldInt(fo.textContent) : null;
    if (_ldRealRef(fr) && fv !== null) {
      if (((fv >>> 0) & 0x8000) === 0) add('quick', 'This field control is included in Quick Find (field Options bit 0x8000 “Disable for Quick Find” is off) — a field setting, not whether Quick Find is used at run time.');
      else notes.push('This field control is excluded from Quick Find (field Options bit 0x8000).');
    }
  }
  return { badges: out, notes: notes, options: opt };
}

function _ldBounds(el) {
  var b = _ldChild(el, 'Bounds');
  if (!b) return null;
  var o = {};
  var keys = ['top', 'left', 'bottom', 'right'];
  for (var i = 0; i < keys.length; i++) {
    var n = _ldNum(b.getAttribute(keys[i]));
    if (n === null) return null;
    o[keys[i]] = n;
  }
  return o;
}

// ── Scene ──────────────────────────────────────────────────────────────────────────────────────

// layoutXml: the layout's retained source. themeXmls: this file's retained Theme sources.
// Every object element is listed, in document order (z = the Objects tab ordinal).
function cfmLayoutScene(layoutXml, themeXmls) {
  if (!layoutXml) return { error: 'No layout source is stored for this item.' };
  var doc;
  try { doc = new DOMParser().parseFromString(layoutXml, 'application/xml'); } catch (e) { doc = null; }
  if (!doc || doc.getElementsByTagName('parsererror').length) return { error: 'The layout source does not parse.' };
  var root = doc.documentElement;
  var all = Array.prototype.filter.call(doc.getElementsByTagName('*'), function (e) { return CFM_LD_OBJECT_TAGS.has(e.tagName); });
  var zOf = new Map();
  all.forEach(function (e, i) { zOf.set(e, i); });

  var themeInfo = cfmLayoutTheme(_ldChild(root, 'LayoutThemeReference'), themeXmls);
  var theme = themeInfo.theme;
  var width = _ldNum(root.getAttribute('width'));
  if (width !== null && width <= 0) width = null;

  var page = { cls: 'layout_background', style: _ldResolve(theme, ['layout_background'], _ldChild(root, 'LocalCSS')) };

  var objects = all.map(function (e, z) {
    return { z: z, tag: e.tagName, type: e.getAttribute('type') || e.tagName, name: e.getAttribute('name') || '',
             id: e.getAttribute('id') || '', raw: _ldBounds(e), abs: null, frame: 'unplaced', frameNote: '',
             depth: 0, parentZ: -1, part: -1, panel: null, popover: -1, hide: false,
             classes: [], style: null, children: [], rep: _ldRepetition(e),
             text: cfmLayoutText(e, e.getAttribute('type') || ''), images: cfmLayoutImages(e),
             badges: cfmLayoutBadges(e, e.getAttribute('type') || '') };
  });

  objects.forEach(function (o) { o.hide = o.badges.badges.some(function (b) { return b.key === 'hide'; }); });
  var parts = [], height = 0;
  var partsList = _ldChild(root, 'PartsList');
  (partsList ? _ldChildEls(partsList, 'Part') : []).forEach(function (pe, pi) {
    var d = _ldChild(pe, 'Definition');
    var type = pe.getAttribute('type') || (d && d.getAttribute('type')) || 'Part';
    var top = d ? _ldNum(d.getAttribute('absolute')) : null, size = d ? _ldNum(d.getAttribute('size')) : null;
    var cls = CFM_LD_PART_CLASS[type] || '';
    var p = { idx: pi, type: type, name: pe.getAttribute('name') || '', top: top, size: size, cls: cls,
              style: _ldResolve(theme, cls ? [cls] : [], d ? _ldChild(d, 'LocalCSS') : null) };
    if (top !== null && size !== null) height = Math.max(height, top + size);
    parts.push(p);
    var ol = _ldChild(pe, 'ObjectList');
    if (ol) _ldNestedObjects(ol).forEach(function (e) { place(e, null, pi, 0, { top: 0, left: 0 }, 'layout'); });
  });

  // origin: the absolute point this object's raw Bounds are relative to (null when unknown).
  function place(e, parent, partIdx, depth, origin, frame, panelCtx, popoverZ) {
    var o = objects[zOf.get(e)];
    o.part = partIdx; o.depth = depth; o.parentZ = parent ? parent.z : -1;
    o.panel = panelCtx || null; o.popover = popoverZ === undefined ? -1 : popoverZ;
    if (parent) parent.children.push(o.z);
    var ptype = parent ? parent.type : '';
    o.classes = (o.type === 'Panel' && ptype === 'Tab Control') ? ['tab_panel']
      : ((o.type === 'Button' || o.type === 'Popover Button') && ptype === 'Button Bar') ? ['button_bar_segment']
      : (CFM_LD_TYPE_CLASS[o.type] || []).slice();
    o.style = _ldResolve(theme, o.classes, _ldChild(e, 'LocalCSS'));
    _ldIconSetup(o, theme, e);
    if (!o.raw) { o.frame = 'no-bounds'; o.frameNote = 'No Bounds in the source; not drawn.'; }
    else if (!origin) { o.frame = 'unknown'; o.frameNote = 'Its container has no position, so its own position is unknown; not drawn.'; }
    else {
      o.abs = { top: origin.top + o.raw.top, left: origin.left + o.raw.left,
                bottom: origin.top + o.raw.bottom, right: origin.left + o.raw.right };
      o.frame = frame;
      o.frameNote = frame === 'layout' ? 'Bounds are layout coordinates.'
        : frame === 'popover' ? 'Position inferred: a popover panel’s Bounds sit in its button’s frame, not inside the button. FileMaker places the open popover at run time.'
        : 'Bounds are relative to its container (' + ptype + ').';
    }
    var kids = _ldNestedObjects(e), mine = o.abs ? { top: o.abs.top, left: o.abs.left } : null;
    var panelIdx = 0, panelCount = kids.filter(function (k) { return k.getAttribute('type') === 'Panel'; }).length;
    kids.forEach(function (k) {
      var kt = k.getAttribute('type') || '';
      if (kt === 'PopoverPanel' && o.type === 'Popover Button') {
        place(k, o, partIdx, depth + 1, origin, 'popover', panelCtx, zOf.get(k));
      } else if (kt === 'Panel' && (o.type === 'Tab Control' || o.type === 'Slide Control')) {
        place(k, o, partIdx, depth + 1, mine, 'parent', { ctrl: o.z, index: panelIdx++, count: panelCount, outer: panelCtx || null }, o.popover);
      } else {
        place(k, o, partIdx, depth + 1, mine, 'parent', panelCtx, o.popover);
      }
    });
  }

  objects.forEach(function (o) {
    if (o.style) return;   // not reached through a part (a table-view column, …): style its own source, no position
    o.classes = (CFM_LD_TYPE_CLASS[o.type] || []).slice();
    o.style = _ldResolve(theme, o.classes, _ldChild(all[o.z], 'LocalCSS'));
    _ldIconSetup(o, theme, all[o.z]);
    o.frameNote = 'Not inside the layout\u2019s parts in the source; its Bounds are not interpreted as a layout position.';
  });

  objects.forEach(function (o) { if (o.type === 'Tab Control' && o.abs) o.tabs = cfmLayoutTabs(o, all[o.z], objects, all, theme); });

  // A Button Bar's abutting segments: when their facing borders are IDENTICAL (colour, width, style) the
  // shared edge is drawn once — by whichever segment is painted later, decided at draw time. Differing
  // borders are both drawn. Independent controls are never treated as a bar.
  var edgeKey = function (st, side) {
    var col = _ldP(st, 'border-' + side + '-color'), wd = _ldP(st, 'border-' + side + '-width'), sy = _ldP(st, 'border-' + side + '-style');
    return col && col.a && wd && sy && sy !== 'none' ? cfmCssColorText(col) + '|' + wd + '|' + sy : '';
  };
  var barPairs = [];
  objects.forEach(function (bar) {
    if (bar.type !== 'Button Bar') return;
    var segs = bar.children.map(function (z) { return objects[z]; }).filter(function (c) { return c.abs; });
    for (var i = 1; i < segs.length; i++) {
      var a = segs[i - 1], b = segs[i], p = a.abs, c = b.abs, pair = null;
      if (p.right === c.left && p.top === c.top && p.bottom === c.bottom) pair = { a: a.z, b: b.z, aSide: 'right', bSide: 'left' };
      else if (p.bottom === c.top && p.left === c.left && p.right === c.right) pair = { a: a.z, b: b.z, aSide: 'bottom', bSide: 'top' };
      if (!pair) continue;
      var ka = edgeKey(a.style, pair.aSide), kb = edgeKey(b.style, pair.bSide);
      pair.same = !!ka && ka === kb;
      a.barEdges = (a.barEdges || []).concat([pair.same ? 'shares its ' + pair.aSide + ' edge with #' + b.z + ' (identical, drawn once)'
        : 'its ' + pair.aSide + ' edge and #' + b.z + '\u2019s differ or are absent, so both are drawn']);
      b.barEdges = (b.barEdges || []).concat([pair.same ? 'shares its ' + pair.bSide + ' edge with #' + a.z + ' (identical, drawn once)'
        : 'its ' + pair.bSide + ' edge and #' + a.z + '\u2019s differ or are absent, so both are drawn']);
      barPairs.push(pair);
    }
  });

  // Drawing extent: the page plus every placed object, negative positions included. A span beyond
  // CFM_LD_MAX_SPAN is clipped, and said so; clipped objects remain listed and inspectable.
  var x0 = 0, y0 = 0, x1 = width || 0, y1 = height;
  objects.forEach(function (o) {
    if (!o.abs) return;
    x0 = Math.min(x0, o.abs.left); y0 = Math.min(y0, o.abs.top);
    x1 = Math.max(x1, o.abs.right); y1 = Math.max(y1, o.abs.bottom);
  });
  var clipped = false;
  if (x1 - x0 > CFM_LD_MAX_SPAN) { x0 = Math.max(x0, -CFM_LD_MAX_SPAN / 4); x1 = x0 + CFM_LD_MAX_SPAN; clipped = true; }
  if (y1 - y0 > CFM_LD_MAX_SPAN) { y0 = Math.max(y0, -CFM_LD_MAX_SPAN / 4); y1 = y0 + CFM_LD_MAX_SPAN; clipped = true; }
  objects.forEach(function (o) {
    o.offView = !!o.abs && (o.abs.right < x0 || o.abs.left > x1 || o.abs.bottom < y0 || o.abs.top > y1);
  });
  return { error: '', width: width, height: height,
           extent: { x: x0, y: y0, w: Math.max(x1 - x0, 1), h: Math.max(y1 - y0, 1) }, clipped: clipped, barPairs: barPairs,
           theme: themeInfo, page: page, parts: parts, objects: objects };
}

// One object's own source, serialized only when the user asks: the element at document-order ordinal z
// over the three object forms (its nested objects included, as in the source). Nothing else is serialized.
function cfmObjectSourceXml(layoutXml, z) {
  if (!layoutXml) return { xml: '', error: 'No layout source is stored for this item.' };
  var doc;
  try { doc = new DOMParser().parseFromString(layoutXml, 'application/xml'); } catch (e) { doc = null; }
  if (!doc || doc.getElementsByTagName('parsererror').length) return { xml: '', error: 'The layout source does not parse.' };
  var objs = Array.prototype.filter.call(doc.getElementsByTagName('*'), function (e) { return CFM_LD_OBJECT_TAGS.has(e.tagName); });
  if (!objs[z]) return { xml: '', error: 'Object #' + z + ' is not in the layout source.' };
  return { xml: new XMLSerializer().serializeToString(objs[z]), error: '' };
}

// Is this object drawn under the current panel choice and popover state?
function cfmLayoutShown(scene, o, panelPick, openPopover) {
  if (!o.abs) return false;
  if (o.popover >= 0 && o.popover !== openPopover) return false;
  for (var p = o.panel; p; p = p.outer) if ((panelPick[p.ctrl] || 0) !== p.index) return false;
  return true;
}

// The objects that a selection makes reachable: the panel choices and popover it needs to be drawn.
function cfmLayoutReveal(scene, z) {
  var o = scene.objects[z], pick = {};
  if (!o) return { pick: pick, popover: -1 };
  for (var p = o.panel; p; p = p.outer) pick[p.ctrl] = p.index;
  var pop = o.popover;
  if (pop < 0 && o.type === 'Popover Button') {
    var k = o.children.map(function (c) { return scene.objects[c]; }).find(function (c) { return c.type === 'PopoverPanel'; });
    if (k) pop = k.z;
  }
  return { pick: pick, popover: pop };
}

// ── Drawing: only parsed numbers and normalised colours reach the markup ────────────────────────

function _ldEsc(s) { return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;'); }
function _ldN(n) { return String(Math.round(n * 100) / 100); }
function _ldP(st, k) { var p = st && st.props[k]; return p ? p.value : null; }

function _ldBox(x, y, w, h, st, extra, skip) {
  var out = '', bg = _ldP(st, 'background-color');
  var r = _ldP(st, 'border-top-left-radius');
  var rr = r !== null && ['border-top-right-radius', 'border-bottom-left-radius', 'border-bottom-right-radius']
    .every(function (k) { return _ldP(st, k) === r; }) ? Math.min(r, w / 2, h / 2) : 0;
  if (bg && bg.a > 0) out += '<rect x="' + _ldN(x) + '" y="' + _ldN(y) + '" width="' + _ldN(w) + '" height="' + _ldN(h) + '"' +
    (rr ? ' rx="' + _ldN(rr) + '"' : '') + ' fill="' + cfmCssColorText(bg) + '"' + (extra || '') + '/>';
  ['top', 'right', 'bottom', 'left'].forEach(function (side) {
    var c = _ldP(st, 'border-' + side + '-color'), wd = _ldP(st, 'border-' + side + '-width'), sy = _ldP(st, 'border-' + side + '-style');
    if (!c || !c.a || !wd || !sy || sy === 'none' || (skip && skip[side])) return;
    var x1 = x, y1 = y, x2 = x + w, y2 = y;
    if (side === 'right') { x1 = x2 = x + w; y2 = y + h; }
    if (side === 'bottom') { y1 = y2 = y + h; }
    if (side === 'left') { x2 = x; y2 = y + h; }
    var dash = sy === 'dashed' ? ' stroke-dasharray="' + _ldN(wd * 3) + ' ' + _ldN(wd * 2) + '"' : sy === 'dotted' ? ' stroke-dasharray="' + _ldN(wd) + ' ' + _ldN(wd) + '"' : '';
    out += '<line x1="' + _ldN(x1) + '" y1="' + _ldN(y1) + '" x2="' + _ldN(x2) + '" y2="' + _ldN(y2) + '" stroke="' + cfmCssColorText(c) + '" stroke-width="' + _ldN(wd) + '"' + dash + '/>';
  });
  return out;
}

// labels: z → a field's layout-mode caption (`TO::Field`). Text, Button and Popover Button draw their own
// literal text from the scene. images: z → [{url, role, iconSize}] already decoded for shown objects.
function cfmLayoutSvg(scene, opts) {
  opts = opts || {};
  var pick = opts.panelPick || {}, pop = opts.openPopover === undefined ? -1 : opts.openPopover;
  var sel = opts.selected === undefined ? -1 : opts.selected, labels = opts.labels || {}, images = opts.images || {};
  // Temporary inspection order: the elevated object and its descendants are painted after everything
  // else, keeping their own order. The scene, its z ordinals and the source are untouched.
  var lift = cfmLayoutSubtree(scene, opts.elevate === undefined ? -1 : opts.elevate);
  var X = scene.extent.x, Y = scene.extent.y, W = scene.extent.w, H = scene.extent.h, LW = scene.width || W;
  // The viewport (only) also covers the badges of shown objects, which may sit outside their Bounds;
  // object, part and page geometry and the scene extent are unchanged.
  var vx0 = X, vy0 = Y, vx1 = X + W, vy1 = Y + H;
  scene.objects.forEach(function (o) {
    if (!cfmLayoutShown(scene, o, pick, pop)) return;
    _ldBadgeRows(o, o.abs, Math.max(o.abs.right - o.abs.left, 0.5), Math.max(o.abs.bottom - o.abs.top, 0.5)).forEach(function (bb) {
      vx0 = Math.min(vx0, bb.x0); vy0 = Math.min(vy0, bb.y0); vx1 = Math.max(vx1, bb.x1); vy1 = Math.max(vy1, bb.y1);
    });
  });
  // Bounded: at most CFM_LD_BADGE_PAD beyond the (possibly clipped) scene extent, so a far-off object's
  // badges never undo the 40,000 pt clip; such objects stay listed and inspectable as before.
  vx0 = Math.max(vx0, X - CFM_LD_BADGE_PAD); vy0 = Math.max(vy0, Y - CFM_LD_BADGE_PAD);
  vx1 = Math.min(vx1, X + W + CFM_LD_BADGE_PAD); vy1 = Math.min(vy1, Y + H + CFM_LD_BADGE_PAD);
  var VW = vx1 - vx0, VH = vy1 - vy0;
  var s = '<svg xmlns="http://www.w3.org/2000/svg" class="ld-svg" viewBox="' + _ldN(vx0 - 1) + ' ' + _ldN(vy0 - 1) + ' ' + _ldN(VW + 2) + ' ' + _ldN(VH + 2) +
    '" width="' + _ldN(VW + 2) + '" height="' + _ldN(VH + 2) + '" role="img" aria-label="Layout view">';
  // Without a usable layout width there is no page to draw: no page or part layer is invented from
  // the objects' extent. Objects still draw at their own positions.
  if (scene.width) {
    s += '<rect class="ld-page-edge" x="0" y="0" width="' + _ldN(LW) + '" height="' + _ldN(Math.max(scene.height, 1)) + '"/>';
    s += _ldBox(0, 0, LW, Math.max(scene.height, 1), scene.page.style);
  }
  scene.parts.forEach(function (p) {
    if (!scene.width || p.top === null || p.size === null) return;
    s += _ldBox(0, p.top, LW, p.size, p.style);
    s += '<line class="ld-part-edge" x1="0" y1="' + _ldN(p.top + p.size) + '" x2="' + _ldN(LW) + '" y2="' + _ldN(p.top + p.size) + '"/>';
    s += '<text class="ld-part-label" x="2" y="' + _ldN(p.top + p.size - 2) + '">' + _ldEsc(p.type) + '</text>';
  });
  var selBox = '', lifted = [], order = [];
  scene.objects.forEach(function (o) {
    if (!cfmLayoutShown(scene, o, pick, pop)) return;
    if (lift.has(o.z)) lifted.push(o); else order.push(o);
  });
  order = order.concat(lifted);
  // Identical shared bar edges: suppress the facing edge of the segment painted EARLIER, keeping the one
  // painted later (so a temporarily elevated segment keeps its full seam).
  var rank = {}, skip = {};
  order.forEach(function (o, i) { rank[o.z] = i; });
  (scene.barPairs || []).forEach(function (p) {
    if (!p.same || rank[p.a] === undefined || rank[p.b] === undefined) return;
    var early = rank[p.a] < rank[p.b] ? { z: p.a, side: p.aSide } : { z: p.b, side: p.bSide };
    (skip[early.z] = skip[early.z] || {})[early.side] = true;
  });
  order.forEach(function (o) { if (!lift.has(o.z)) s += _ldObject(o); });
  if (lifted.length) s += '<g class="ld-elevated">' + lifted.map(_ldObject).join('') + '</g>';
  return s + selBox + '</svg>';

  function _ldObject(o) {
    var s = '';
    var a = o.abs, w = Math.max(a.right - a.left, 0.5), h = Math.max(a.bottom - a.top, 0.5);
    s += '<g data-z="' + o.z + '" class="ld-obj' + (o.hide ? ' ld-hide' : '') + (o.frame === 'popover' ? ' ld-inferred' : '') + '">';
    s += '<title>' + _ldEsc('#' + o.z + ' ' + o.type + (o.name ? ' “' + o.name + '”' : '') + (o.style && o.style.styleName ? ' [' + o.style.styleName + ']' : '')) + '</title>';
    // Button content by its displayType: an icon beside / above / below its label is laid out WITH the
    // label inside the text box; icon only draws no label; text only draws no icon.
    var lay = o.iconLayout, hasLabel = !!(o.text && o.text.text && !o.text.calc);
    var known = Object.prototype.hasOwnProperty.call(CFM_LD_ICON_LAYOUT, lay);
    var inlineIcon = known && lay >= 2 && (hasLabel || (o.text && o.text.labelCalc)) ? (images[o.z] || []).find(function (i) { return i.role === 'icon'; }) || null : null;
    // Graphics as before (under the object's box); a button's icon is content, painted over its background.
    var lateIcons = [];
    (images[o.z] || []).forEach(function (im) {
      if (im === inlineIcon || (im.role === 'icon' && known && lay === 0)) return;
      if (im.role === 'icon') lateIcons.push(im); else s += _ldImage(a.left, a.top, w, h, im);
    });
    var iconBox = inlineIcon ? { url: inlineIcon.url, size: inlineIcon.iconSize, layout: lay,
      pad: o.iconStyle && o.iconStyle.props['-fm-icon-padding'] ? o.iconStyle.props['-fm-icon-padding'].value : null } : null;
    var cells = _ldRepCells(o);
    var boxes = cells || [{ rep: 0, top: a.top, left: a.left, bottom: a.bottom, right: a.right }];
    if (o.tabBody) {
      // A tab panel's body sits below its control's header strip; its Bounds are unchanged.
      var bt = Math.max(Math.min(o.tabBody.top, a.bottom), a.top);
      boxes = [];
      s += '<g class="ld-cell ld-tab-body">' + _ldBox(a.left, bt, w, Math.max(a.bottom - bt, 0.5), o.tabBody.style) + '</g>';
    }
    boxes.forEach(function (c) {
      var cw = Math.max(c.right - c.left, 0.5), chh = Math.max(c.bottom - c.top, 0.5);
      s += '<g class="ld-cell"' + (c.rep ? ' data-rep="' + c.rep + '"' : '') + '>' + _ldBox(c.left, c.top, cw, chh, o.style, '', skip[o.z]);
      if (known && lay === 1) { /* icon only: the stored label is not shown */ }
      else if (hasLabel) s += _ldTextBox(c.left, c.top, cw, chh, o.style, o.text, false, iconBox);
      else if (o.text && o.text.labelCalc)   // a dynamic button label: a fixed placeholder, never a value
        s += _ldTextBox(c.left, c.top, cw, chh, o.style, { text: 'Calculation', runs: [] }, false, iconBox).replace(/class="ld-text(?=[" ])/, 'class="ld-text ld-text-calc');
      else if (labels[o.z]) s += _ldTextBox(c.left, c.top, cw, chh, o.style,
        { text: labels[o.z] + (c.rep ? ' [' + c.rep + ']' : ''), runs: [] }, true);
      s += '</g>';
    });
    lateIcons.forEach(function (im) { s += _ldImage(a.left, a.top, w, h, im); });
    // A tab panel is picked on its body: its hit area must not lie over its control's headers.
    var ht = o.tabBody ? Math.max(Math.min(o.tabBody.top, a.bottom), a.top) : a.top;
    s += '<rect class="ld-hit" x="' + _ldN(a.left) + '" y="' + _ldN(ht) + '" width="' + _ldN(w) + '" height="' + _ldN(Math.max(a.bottom - ht, 0.5)) + '"/>';
    if (o.tabs && o.tabs.ok) s += _ldTabs(o, pick[o.z] || 0);
    s += _ldBadges(o, a, w, h) + '</g>';
    if (o.z === sel) selBox = '<rect class="ld-sel" x="' + _ldN(a.left) + '" y="' + _ldN(a.top) + '" width="' + _ldN(w) + '" height="' + _ldN(h) + '"/>';
    return s;
  }
}

// z ordinals of an object and every object nested under it (its subtree), in z order.
function cfmLayoutSubtree(scene, z) {
  var out = new Set();
  if (!scene || !scene.objects[z]) return out;
  out.add(z);
  scene.objects.forEach(function (o) {
    for (var p = o.parentZ; p >= 0; p = scene.objects[p].parentZ) if (p === z) { out.add(o.z); return; }
  });
  return out;
}

// Literal text in an XHTML box the browser wraps and clips to the object's Bounds, with installed fonts
// and a generic fallback — static layout-mode text, not FileMaker's pixel metrics. Everything reaching
// the markup is escaped text, a parsed number, a normalised colour or a validated font name.
var CFM_LD_ICON_FLOW = { 2: 'column', 3: 'column-reverse', 4: 'row', 5: 'row-reverse' };
var CFM_LD_ALIGN_FLEX = { left: 'flex-start', center: 'center', right: 'flex-end' };
function _ldTextBox(x, y, w, h, st, content, nowrap, icon) {
  var fs = _ldP(st, 'font-size') || Math.min(12, Math.max(h - 2, 4));
  var col = _ldP(st, 'color'), al = _ldP(st, 'text-align'), fw = _ldP(st, 'font-weight'), fst = _ldP(st, 'font-style');
  var fam = _ldP(st, 'font-family'), va = st && st.textVAlign ? st.textVAlign.value : null;
  var css = 'font-size:' + _ldN(fs) + 'px;';
  // Vertical alignment moves the ONE inner block as a whole; `safe` keeps the start of text that is
  // taller than the box visible (top) instead of centring it out of view. No value: top, as before.
  if (va) css += 'display:flex;flex-direction:column;justify-content:' + (va === 'center' ? 'safe center' : va === 'bottom' ? 'safe flex-end' : 'flex-start') + ';';
  if (fam) css += 'font-family:' + cfmFontCss(fam) + ';';
  if (col) css += 'color:' + cfmCssColorText(col) + ';';
  if (al) css += 'text-align:' + al + ';';
  if (fw) css += 'font-weight:' + fw + ';';
  if (fst) css += 'font-style:' + fst + ';';
  ['top', 'right', 'bottom', 'left'].forEach(function (k) {
    var v = _ldP(st, 'padding-' + k);
    if (v !== null) css += 'padding-' + k + ':' + _ldN(v) + 'px;';
  });
  var text = String(content.text), body = '', at = 0;
  (content.runs || []).forEach(function (r) {
    if (r.a > at) body += _ldEsc(text.slice(at, r.a));
    var rs = r.style, rc = '';
    if (rs.size !== null) rc += 'font-size:' + _ldN(rs.size) + 'px;';
    if (rs.family) rc += 'font-family:' + cfmFontCss(rs.family) + ';';
    if (rs.bold !== null) rc += 'font-weight:' + (rs.bold ? 'bold' : 'normal') + ';';
    if (rs.italic !== null) rc += 'font-style:' + (rs.italic ? 'italic' : 'normal') + ';';
    body += rc ? '<span style="' + _ldEsc(rc) + '">' + _ldEsc(text.slice(r.a, r.b)) + '</span>' : _ldEsc(text.slice(r.a, r.b));
    at = r.b;
  });
  body += _ldEsc(text.slice(at));
  var inner = '';
  if (icon && _LD_BLOB_RE.test(icon.url || '') && CFM_LD_ICON_FLOW[icon.layout]) {
    // Icon and label as one group: the flow is the displayType; the group follows text-align and the
    // vertical alignment; -fm-icon-padding is the icon's own padding (pt, or em of this text's size).
    var flow = CFM_LD_ICON_FLOW[icon.layout], al = _ldP(st, 'text-align'), fx = CFM_LD_ALIGN_FLEX[al] || 'flex-start';
    var size = icon.size > 0 ? icon.size : 16, pad = icon.pad ? (icon.pad.unit === 'em' ? _ldN(icon.pad.n) + 'em' : _ldN(icon.pad.n) + 'px') : '0';
    inner = 'display:flex;width:100%;flex-direction:' + flow + ';' + (flow.indexOf('row') === 0
      ? 'align-items:center;justify-content:' + fx + ';' : 'align-items:' + fx + ';');
    body = '<img class="ld-icon" alt="" src="' + _ldEsc(icon.url) + '" style="width:' + _ldN(size) + 'px;height:' + _ldN(size) +
      'px;padding:' + pad + ';flex:none"/><span class="ld-label">' + body + '</span>';
  }
  return '<foreignObject class="ld-text-fo" x="' + _ldN(x) + '" y="' + _ldN(y) + '" width="' + _ldN(w) + '" height="' + _ldN(h) + '">' +
    '<div xmlns="http://www.w3.org/1999/xhtml" class="ld-text' + (nowrap ? ' ld-text-nowrap' : '') + (col ? '' : ' ld-text-plain') +
    '" style="' + _ldEsc(css) + '"><div class="ld-text-in"' + (inner ? ' style="' + _ldEsc(inner) + '"' : '') + '>' + body + '</div></div></foreignObject>';
}

// A decoded image, only as a blob: URL this page created. A graphic is fitted to the Bounds keeping its
// aspect; an icon is a centred square of its IconData size, clamped to the Bounds. FileMaker's graphic
// scaling options and icon placement are not interpreted (the inspector says so).
var _LD_BLOB_RE = /^blob:[A-Za-z0-9:\/._%\-]+$/;
function _ldImage(x, y, w, h, im) {
  if (!im || !_LD_BLOB_RE.test(im.url || '') || (im.role !== 'graphic' && im.role !== 'icon')) return '';
  var ix = x, iy = y, iw = w, ih = h;
  if (im.role === 'icon') {
    var n = Math.min(im.iconSize > 0 ? im.iconSize : Math.min(w, h), w, h);
    ix = x + (w - n) / 2; iy = y + (h - n) / 2; iw = ih = n;
  }
  return '<image class="ld-img" href="' + _ldEsc(im.url) + '" x="' + _ldN(ix) + '" y="' + _ldN(iy) + '" width="' + _ldN(Math.max(iw, 0.5)) +
    '" height="' + _ldN(Math.max(ih, 0.5)) + '" preserveAspectRatio="xMidYMid meet"/>';
}

// Badges in a row inside every object's lower-right corner. The one exception: a SHAPE's sliding arrows
// (Rectangle, Rounded Rectangle, Oval, Line — by source type) sit in a row just outside, below that
// corner. Each badge carries its meaning as a <title>; the inspector lists the same meanings as text.
var CFM_LD_BADGE = 10, CFM_LD_BADGE_PAD = 128;
var CFM_LD_SHAPE_TYPES = new Set(['Rectangle', 'Rounded Rectangle', 'Oval', 'Line']);
// Simple own-drawn glyphs on a 10-unit badge, recognisable rather than letters.
var CFM_LD_GLYPH = {
  hide: '<path class="ld-badge-g" d="M1.5 5 Q5 1.5 8.5 5 Q5 8.5 1.5 5 Z"/><circle class="ld-badge-f" cx="5" cy="5" r="1.3"/><path class="ld-badge-g" d="M2 8 L8 2"/>',
  cond: '<path class="ld-badge-g" d="M5 1.5 L8.5 5 L5 8.5 L1.5 5 Z"/>',
  holder: '<circle class="ld-badge-f" cx="2.6" cy="5" r=".9"/><circle class="ld-badge-f" cx="5" cy="5" r=".9"/><circle class="ld-badge-f" cx="7.4" cy="5" r=".9"/>',
  quick: '<circle class="ld-badge-g" cx="4.3" cy="4.3" r="2.4"/><path class="ld-badge-g" d="M6.1 6.1 L8.5 8.5"/>',
  trigger: '<path class="ld-badge-f" d="M5.8 1 L2.4 5.6 H4.8 L4.2 9 L7.6 4.4 H5.2 Z"/>',
  script: '<path class="ld-badge-g" d="M2.5 1.5 H6.2 L7.5 2.8 V8.5 H2.5 Z M3.8 4.2 H6.2 M3.8 5.7 H6.2 M3.8 7.2 H5.4"/>',
  action: '<rect class="ld-badge-g" x="1.5" y="3" width="7" height="4" rx="1.6"/>',
  up: '<path class="ld-badge-g" d="M5 2 L8 6 M5 2 L2 6 M5 2 V8"/>',
  left: '<path class="ld-badge-g" d="M2 5 L6 2 M2 5 L6 8 M2 5 H8"/>',
  noprint: '<circle class="ld-badge-g" cx="5" cy="5" r="3.2"/><path class="ld-badge-g" d="M2.8 7.2 L7.2 2.8"/>'
};
function _ldGlyph(key) { return CFM_LD_GLYPH[key] || ''; }
// The same icon for the inspector list (static markup keyed by our own badge names only).
function cfmBadgeIcon(key) {
  return CFM_LD_GLYPH[key] ? '<svg class="ld-badge-icon ld-badge-' + key + '" viewBox="0 0 10 10" width="14" height="14" aria-hidden="true">' +
    '<rect class="ld-badge-r" width="10" height="10" rx="2"/>' + CFM_LD_GLYPH[key] + '</svg>' : '';
}
// Where an object's badge row goes — one rule for drawing and for the viewport.
// The badge rows of one object — the single placement used for drawing and for the viewport.
function _ldBadgeRows(o, a, w, h) {
  var list = o.badges && o.badges.badges || [];
  if (!list.length || !a) return [];
  var shape = CFM_LD_SHAPE_TYPES.has(o.type), B = CFM_LD_BADGE, rows = [];
  var inner = list.filter(function (b) { return !(shape && (b.key === 'up' || b.key === 'left')); });
  var outer = list.filter(function (b) { return inner.indexOf(b) < 0; });
  [[inner, true], [outer, false]].forEach(function (r) {
    if (!r[0].length) return;
    var n = r[0].length, x0 = a.left + w - n * (B + 1) - (r[1] ? 1 : 0), y0 = r[1] ? a.top + h - B - 1 : a.top + h + 1;
    rows.push({ inside: r[1], badges: r[0], x0: x0, y0: y0, x1: x0 + n * (B + 1), y1: y0 + B });
  });
  return rows;
}
function _ldBadges(o, a, w, h) {
  var B = CFM_LD_BADGE;
  return _ldBadgeRows(o, a, w, h).map(function (row) {
    var s = '<g class="ld-badges' + (row.inside ? ' ld-badges-in' : ' ld-badges-out') + '">';
    row.badges.forEach(function (b, i) {
      s += '<g class="ld-badge ld-badge-' + b.key + '" data-badge="' + b.key + '" transform="translate(' + _ldN(row.x0 + i * (B + 1)) + ' ' + _ldN(row.y0) + ')">' +
        '<title>' + _ldEsc(b.label + ' — ' + b.detail) + '</title><rect class="ld-badge-r" width="' + B + '" height="' + B + '" rx="2"/>' +
        _ldGlyph(b.key) + '</g>';
    });
    return s + '</g>';
  }).join('');
}

// The header strip: one focusable header per panel, its frame from the source. Hover and focus are CSS
// (custom properties built only from parsed colours), so pointer and keyboard focus never redraw the SVG.
function _ldTabs(o, shown) {
  var t = o.tabs, out = '<g class="ld-tabs" role="tablist" aria-label="' + _ldEsc('Tabs of #' + o.z) + '">';
  t.headers.forEach(function (hd) {
    var f = hd.frame, w = f.right - f.left, h = f.bottom - f.top, on = hd.idx === shown, vars = '';
    CFM_LD_TAB_STATES.forEach(function (st) {
      // Every state's FINAL paint is emitted, unknown included (transparent / no border): a CSS fallback
      // must never revive an earlier state's paint for a value the source made unknown.
      var fl = hd.fill[st];
      vars += '--ldt-' + st + '-bg:' + (fl.bg || 'transparent') + ';--ldt-' + st + '-bd:' + (fl.bd || 'none') +
        ';--ldt-' + st + '-bw:' + (fl.bd ? _ldN(fl.bw) : '0') + 'px;';
      ['top', 'right', 'bottom', 'left'].forEach(function (k) {
        var v = hd.pad[st][k];
        if (typeof v === 'number' && isFinite(v)) vars += '--ldt-' + st + '-p' + k.charAt(0) + ':' + _ldN(v) + 'px;';
      });
    });
    var name = hd.label !== null ? hd.label : 'calculated label';
    out += '<g class="ld-tab' + (on ? ' ld-tab-on' : '') + '" data-tab-ctrl="' + o.z + '" data-tab-idx="' + hd.idx + '" data-tab-panel="' + hd.panelZ +
      '" tabindex="0" role="tab" aria-selected="' + on + '" aria-label="' + _ldEsc('Tab ' + (hd.idx + 1) + ': ' + name) + '" style="' + _ldEsc(vars) + '">' +
      '<title>' + _ldEsc('Tab ' + (hd.idx + 1) + ' of #' + o.z + ': ' + (hd.label !== null ? '“' + hd.label + '”' : 'label is a calculation, not evaluated') +
        ' — a view choice, not the runtime front tab') + '</title>' +
      '<rect class="ld-tab-bg" x="' + _ldN(f.left) + '" y="' + _ldN(f.top) + '" width="' + _ldN(w) + '" height="' + _ldN(h) + '"/>' +
      '<rect class="ld-tab-bd" x="' + _ldN(f.left) + '" y="' + _ldN(f.top) + '" width="' + _ldN(w) + '" height="' + _ldN(h) + '"/>';
    if (hd.label !== null) {
      // Label padding per state comes from CSS (custom properties above), so hover / focus need no redraw.
      out += _ldTextBox(f.left, f.top, w, h, { props: Object.assign({}, t.label.props) }, { text: hd.label, runs: [] }, true)
        .replace(/class="ld-text(?=[" ])/, 'class="ld-tab-label ld-text');
    }
    out += '<rect class="ld-tab-ring" x="' + _ldN(f.left + 1) + '" y="' + _ldN(f.top + 1) + '" width="' + _ldN(Math.max(w - 2, 0.5)) +
      '" height="' + _ldN(Math.max(h - 2, 0.5)) + '"/></g>';
  });
  return out + '</g>';
}
