// Semantic diff of two LaTeX projects: files are read in \input order, macros are expanded with the definition
// in force at each use, and the expanded words are aligned. Offsets are UTF-16 offsets into the named source file.
//
//   node app/src/latex-semantic-diff.mjs --v1 <dir|main.tex> --v2 <dir|main.tex> [--boxes boxes.json
//     --v1-build-hash H --v2-build-hash H] [--out diff.json]
//
// A project is {mainPath?, buildHash?, files: [{path, text | bytes}]}; a box is {version: 'v1'|'v2', buildHash, path,
// line, ...}. Macro hunks take path, defOffset and useOffset from v1; hunk.v1 and hunk.v2 locate both sides.
// before and after read as the PDF prints them (40%); beforeLatex and afterLatex keep the source (40\%) where it differs.
import {parseMinimal} from '@unified-latex/unified-latex-util-parse';

export const SCHEMA = 'falsify.latex-semantic-diff.v1';

const NO_ORIGIN = new Set(), MAX_EDITS = 5000;
const FIGURE = /^(?:wrap|sideways|SC)?figure\*?$/, TABLE = /^(?:wrap|sideways|SC|long)?table\*?$/;
const TEXT_IN_MATH = /^(?:text\w*|mbox|intertext|label|ref|eqref)$/;
const names = (method, list) => list.split(' ').map((name) => [name, method]);
const BUILTINS = new Map([
  ...names('defineCommand', 'newcommand renewcommand providecommand DeclareRobustCommand'),
  ...names('defineTex', 'def edef gdef xdef'),
  ...names('inlineFile', 'input include'),
  ...names('beginEnvironment', 'begin'), ...names('endEnvironment', 'end'),
  ...names('pushScope', 'begingroup bgroup'), ...names('popScope', 'endgroup egroup'),
  ...names('citation', 'cite citep citet citealp citealt citeauthor citeyear parencite textcite autocite nocite'),
  ...names('reference', 'ref eqref autoref cref Cref pageref nameref hyperref bibitem'),
  ...names('noteLabel', 'label'), ...names('noteAsset', 'includegraphics'),
]);

// --- files -------------------------------------------------------------------------------------------------------

function normalizePath(path) {
  const parts = [];
  for (const part of path.replaceAll('\\', '/').split('/')) {
    if (part === '..') parts.pop();
    else if (part && part !== '.') parts.push(part);
  }
  return parts.join('/');
}

function decode(file) {
  if (typeof file.text === 'string') return file.text;
  try {
    return new TextDecoder('utf-8', {fatal: true, ignoreBOM: true}).decode(file.bytes);
  } catch {
    return new TextDecoder('windows-1252').decode(file.bytes);
  }
}

function findMain(project, files) {
  const named = project.mainPath ?? project.mainFile;
  if (named) {
    if (files.has(normalizePath(named))) return normalizePath(named);
    throw new Error(`main file ${named} is not in the project`);
  }
  const tex = [...files.keys()].filter((path) => /\.tex$/i.test(path));
  const mains = tex.filter((path) => /^[^%\n]*\\begin\s*\{document\}/m.test(decode(files.get(path))));
  const found = mains.length || tex.length > 1 ? mains : tex;
  if (found.length === 1) return found[0];
  throw new Error(found.length ? `several files hold \\begin{document}; set mainPath to one of ${found.join(', ')}`
    : 'no .tex file holds \\begin{document}; set mainPath');
}

// --- tokens ------------------------------------------------------------------------------------------------------
// The syntax tree becomes a flat list, so that a macro body may open a group or an environment that it does not close.

const isText = (token, value) => token?.type === 'text' && token.value === value;
const rawToken = (token) => (token.type === 'macro' ? token.escape : '') + token.value;

function flatten(nodes, base, out = [], math = false) {
  let previous = null;
  for (const [i, node] of nodes.entries()) {
    const start = node.position?.start.offset ?? base.start, end = node.position?.end.offset ?? base.end;
    const put = (type, value, from = start, to = end) => out.push({...base, type, value, start: from, end: to, escape: node.escapeToken ?? '\\'});
    const visit = FLATTEN[node.type] ?? verbatim;
    visit(node, {put, start, end, out, math, base: {...base, start, end}, previous, next: nodes[i + 1]});
    previous = node;
  }
  return out;
}

const space = (node, {put, math}) => { if (!math) put('space', ' '); };
const verbatim = (node, {put, start, end}) => { if (node.env !== 'comment') putLines(put, node.content, start, end); };

// In "$40 to $50" the parser takes "40 to " for a formula: an amount and prose up to the $ of the next amount.
const CURRENCY = /^\$\d+(?:[.,]\d+)*\s+(?:(?:to|and|or|from|vs|versus|per|for|in|than|but|through|until)\b[^=+\\^_{}$]*|[-\u2013\u2014]{1,3}\s*)\$$/;

/** base.currencySource is the file's text when currency is to keep its spaces. */
const isCurrency = (node, {currencySource, start, end}, next) => node.type === 'inlinemath' && next?.type === 'string'
  && /^\d/.test(next.content) && CURRENCY.test(currencySource?.slice(start, end) ?? '');

function mathNode(node, {put, start, end, out, base, next}) {
  const fence = node.type === 'inlinemath' ? '$' : '$$';
  put('text', fence, start, start + 1);
  flatten(node.content, base, out, !isCurrency(node, base, next));
  put('text', fence, end - 1, end);
}

function environment(node, {put, start, end, out, base}) {
  const wrapped = (name, from, to) => {
    put('macro', name, from, to);
    put('open', '{', from, to);
    put('text', node.env.content ?? node.env, from, to);
    put('close', '}', from, to);
  };
  wrapped('begin', start, start + 6);
  flatten(node.content, base, out, node.type === 'mathenv');
  wrapped('end', end - 1, end);
}

function group(node, {put, start, end, out, math, base, previous}) {
  put('open', '{', start, start + 1);
  flatten(node.content, base, out, math && !TEXT_IN_MATH.test(previous?.content ?? ''));
  put('close', '}', end - 1, end);
}

const FLATTEN = {
  string: (node, {put}) => put('text', node.content),
  macro: (node, {put}) => put('macro', node.content),
  whitespace: space, parbreak: space,
  comment: (node, context) => { if (node.leadingWhitespace) space(node, context); },
  group, inlinemath: mathNode, displaymath: mathNode, environment, mathenv: environment,
};

function putLines(put, content, start, end) {
  for (const piece of content.match(/\s+|\S+/g) ?? []) put(/\s/.test(piece) ? 'space' : 'text', piece, start, end);
}

// --- expansion ---------------------------------------------------------------------------------------------------
// Normal order: `pending` holds the tokens still to read, next one last. Every token carries the macros whose bodies
// produced it (origin), so \a inside the expansion of \a is a cycle while \wrap{\wrap{x}} is not. Arguments are
// substituted unexpanded and keep their own origin.

class Expander {
  constructor(files, mainPath, preserveCurrencySpace) {
    Object.assign(this, {files, mainPath, preserveCurrencySpace, pending: [], atoms: [], calls: [], floats: [], openFloats: []});
    this.scopes = [new Map()];
    this.diagnostics = new Map();
    this.spent = 0;
    this.sourceLength = 0;
    this.halted = false;
    this.pushFile(mainPath, new Set([mainPath]), null);
  }

  run() {
    while (this.pending.length) this.step(this.pending.at(-1));
    for (const call of this.calls.toReversed()) if (call.parent) call.parent.to = Math.max(call.parent.to, call.to);
    return this;
  }

  report(code, token, extra) {
    const key = [code, token.path, token.start, token.value].join('\n');
    if (!this.diagnostics.has(key)) this.diagnostics.set(key, {code, path: token.path, offset: token.start, ...extra});
  }

  pushFile(path, ancestors, call) {
    const text = decode(this.files.get(path)), base = {path, origin: NO_ORIGIN, ancestors, call, start: 0, end: 0};
    this.sourceLength += text.length;
    let tokens;
    try {
      tokens = flatten(parseMinimal(text).content, this.preserveCurrencySpace ? {...base, currencySource: text} : base);
    } catch (error) {
      this.report('PARSE_ERROR', base, {message: error.message});
      tokens = [];
      putLines((type, value) => tokens.push({...base, type, value}), text);
    }
    this.push(tokens);
  }

  push(tokens) { for (let i = tokens.length - 1; i >= 0; i--) this.pending.push(tokens[i]); }
  at(k) { return this.pending[this.pending.length - 1 - k]; }
  slice(from, to) { return Array.from({length: to - from}, (_, i) => this.at(from + i)); }
  drop(count) { this.pending.length -= count; }

  emit(token, extra) {
    const control = token.type === 'macro' && /^[A-Za-z@]+$/.test(token.value);
    const space = token.type === 'space' || isText(token, '~') || rawToken(token) === '\\ ';
    if (token.call) token.call.to = this.atoms.length + 1;
    this.atoms.push({type: token.type, text: space ? ' ' : rawToken(token), space, control, path: token.path, start: token.start,
      end: token.end, ...extra});
  }

  step(token) {
    if (token.type === 'macro' && token.escape) return this.stepMacro(token);
    if (token.type === 'open') this.pushScope();
    if (token.type === 'close') this.popScope();
    this.emit(token, token.mark);
    if (token.mark?.mark === 'end' && token.mark.kind === 'citation') this.trimKeys();
    this.drop(1);
  }

  stepMacro(token) {
    if (token.value === 'xspace') return this.drop(1);
    const def = this.lookup(token.value), builtin = BUILTINS.get(token.value);
    if (def ? !def.unsupported && this.expand(token, def) : builtin && this[builtin](token)) return;
    this.emit(token);
    this.drop(1);
  }

  // --- readers: k counts from the next token; each returns the tokens read and the k after them

  skipSpace(k) {
    while (this.at(k)?.type === 'space') k++;
    return k;
  }

  readUntil(k, isEnd) {
    let depth = 0;
    for (let i = k; this.at(i); i++) {
      const token = this.at(i);
      if (depth === 0 && isEnd(token)) return {tokens: this.slice(k, i), next: i + 1};
      depth += (token.type === 'open') - (token.type === 'close');
      if (depth < 0) return null;
    }
    return null;
  }

  readGroup(k) {
    k = this.skipSpace(k);
    return this.at(k)?.type === 'open' ? this.readUntil(k + 1, (token) => token.type === 'close') : null;
  }

  readBracket(k) {
    k = this.skipSpace(k);
    return isText(this.at(k), '[') ? this.readUntil(k + 1, (token) => isText(token, ']')) : null;
  }

  readArgument(k) {
    k = this.skipSpace(k);
    const token = this.at(k);
    if (!token || token.type === 'close') return null;
    if (token.type === 'open') return this.readGroup(k);
    const [first, ...rest] = token.type === 'text' ? token.value : [];
    // An unbraced argument is one character, so \half1.5 takes the 1 and leaves .5 for later.
    if (rest.length) this.pending.splice(this.pending.length - 1 - k, 1, {...token, value: rest.join('')}, {...token, value: first});
    return {tokens: [this.at(k)], next: k + 1};
  }

  /** \name*[note][note]{body} at the head of the queue, or null. */
  readCommand() {
    let k = this.skipSpace(1);
    const star = isText(this.at(k), '*') ? '*' : '', notes = [];
    if (star) k++;
    for (let note = this.readBracket(k); note; note = this.readBracket(k)) {
      notes.push(note.tokens);
      k = note.next;
    }
    const body = this.readGroup(k);
    return body && {star, notes, body: body.tokens, next: body.next, end: this.at(body.next - 1).end};
  }

  // --- definitions

  pushScope() { this.scopes.push(new Map()); }
  popScope() { if (this.scopes.length > 1) this.scopes.pop(); }
  lookup(name) { return this.scopes.findLast((scope) => scope.has(name))?.get(name); }

  defineCommand(token) {
    const def = this.readDefinition();
    if (!def) {
      this.report('UNSUPPORTED_DEFINITION', token);
      return false;
    }
    if (token.value !== 'providecommand' || !this.lookup(def.target.value)) this.define(def.target, token, def);
    this.drop(def.next);
    return true;
  }

  /** {\\name}[count][default]{body} after a definition command, or null. */
  readDefinition() {
    let k = this.skipSpace(1);
    if (isText(this.at(k), '*')) k = this.skipSpace(k + 1);
    const name = this.at(k)?.type === 'macro' ? {tokens: [this.at(k)], next: k + 1} : this.readGroup(k);
    const [target, ...others] = name?.tokens.filter((t) => t.type !== 'space') ?? [];
    if (target?.type !== 'macro' || others.length) return null;
    const count = this.readBracket(name.next), fallback = count && this.readBracket(count.next);
    const body = this.readArgument((fallback ?? count ?? name).next), arity = count ? rawText(count.tokens) : '0';
    return body && /^\d$/.test(arity) ? {target, arity: Number(arity), fallback: fallback?.tokens ?? null, body: body.tokens, next: body.next} : null;
  }

  defineTex(token) {
    const k = this.skipSpace(1), target = this.at(k), from = this.skipSpace(k + 1);
    let open = from;
    while (this.at(open) && !/^(?:open|close)$/.test(this.at(open).type)) open++;
    const body = target?.type === 'macro' && this.readGroup(open);
    if (!body) {
      this.report('UNSUPPORTED_DEFINITION', token);
      return false;
    }
    const pattern = this.slice(from, open).map(rawToken).join(''), arity = pattern.length / 2;
    if (/[gx]def/.test(token.value)) for (const scope of this.scopes.slice(1)) scope.delete(target.value);
    const scope = /[gx]def/.test(token.value) ? this.scopes[0] : this.scopes.at(-1);
    if (pattern === '#1#2#3#4#5#6#7#8#9'.slice(0, pattern.length) && Number.isInteger(arity)) {
      this.define(target, token, {arity, fallback: null, body: body.tokens}, scope);
    } else {
      // The definition and its uses stay in the text as written, so a changed body is still a difference.
      this.report('UNSUPPORTED_DEF_PATTERN', token, {macroName: target.value, pattern});
      scope.set(target.value, {unsupported: true});
      for (const raw of this.slice(0, body.next)) this.emit(raw);
    }
    this.drop(body.next);
    return true;
  }

  define(target, token, {arity, fallback, body}, scope = this.scopes.at(-1)) {
    const raw = JSON.stringify([arity, fallback && rawText(fallback), rawText(body)]);
    scope.set(target.value, {arity, fallback, body, raw, path: token.path, start: token.start});
  }

  // --- macro calls

  readArguments(token, def) {
    const args = [];
    let next = 1;
    if (def.fallback) {
      const option = this.readBracket(next);
      args.push(option?.tokens ?? def.fallback.map((t) => this.fromBody(t, token)));
      next = option?.next ?? next;
    }
    while (args.length < def.arity) {
      const arg = this.readArgument(next);
      if (!arg) return null;
      args.push(arg.tokens);
      next = arg.next;
    }
    // \result{} ends the macro name; the braces print nothing.
    if (!def.arity && this.at(1)?.type === 'open' && this.at(2)?.type === 'close') next = 3;
    return {args, next};
  }

  fromBody(bodyToken, {value, origin, ancestors, path, start, end}) {
    return {...bodyToken, origin: new Set(origin).add(value), ancestors, path, start, end};
  }

  substitute(token, def, args) {
    const {ancestors, path, start, end} = token, origin = new Set(token.origin).add(token.value), out = [];
    for (let i = 0; i < def.body.length; i++) {
      const own = {...def.body[i], origin, ancestors, path, start, end}, next = def.body[i + 1];
      const slot = isText(own, '#') && next?.type === 'text' && next.value;
      if (slot === '#') {
        i++;
        out.push(own);
      } else if (slot && args[slot[0] - 1]) {
        i++;
        for (const arg of args[slot[0] - 1]) out.push(arg);
        if (slot.length > 1) out.push({...own, value: slot.slice(1)});
      } else out.push(own);
    }
    return out;
  }

  expand(token, def) {
    if (this.halted) return false;
    if (token.origin.has(token.value)) {
      this.report('MACRO_CYCLE', token, {macroName: token.value});
      return false;
    }
    const read = this.readArguments(token, def);
    if (!read) {
      this.report('MISSING_ARGUMENT', token, {macroName: token.value});
      return false;
    }
    const body = this.substitute(token, def, read.args), limit = Math.max(200_000, 10 * this.sourceLength);
    this.spent += body.reduce((sum, t) => sum + t.value.length, 1);
    if (this.spent > limit) {
      this.halted = true;
      this.report('EXPANSION_LIMIT', token, {macroName: token.value, limit, message: 'macros from here on stay unexpanded'});
      return false;
    }
    const at = this.atoms.length, {path, start, end} = token;
    const call = {name: token.value, def, parent: token.call, path, start, end, from: at, to: at};
    this.calls.push(call);
    this.drop(read.next);
    this.push(body.map((t) => ({...t, call})));
    return true;
  }

  // --- commands with a meaning of their own

  inlineFile(token) {
    const command = this.readCommand();
    let next = command?.next, name = command && rawText(command.body);
    if (!command) {
      const from = next = this.skipSpace(1);
      while (this.at(next)?.type === 'text') next++;
      name = this.slice(from, next).map(rawToken).join('');
    }
    const path = [`${this.mainPath}/../${name}`, name].flatMap((p) => [`${p}.tex`, p]).map(normalizePath)
      .find((p) => this.files.has(p));
    if (!path || token.ancestors.has(path)) {
      this.report(path ? 'INPUT_CYCLE' : 'MISSING_INPUT', token, {file: name});
      return false;
    }
    this.drop(next);
    this.pushFile(path, new Set(token.ancestors).add(path), token.call);
    return true;
  }

  beginEnvironment(token) {
    const name = this.readGroup(1), env = name && rawText(name.tokens);
    this.pushScope();
    const code = FIGURE.test(env) ? 'MISSING_FIGURE' : TABLE.test(env) ? 'MISSING_TABLE' : null;
    if (!code) return false;
    const float = {code, env, path: token.path, start: token.start, labels: [], assets: [], from: this.atoms.length};
    this.floats.push(float);
    this.openFloats.push(float);
    return false;
  }

  endEnvironment() {
    const name = this.readGroup(1), env = name && rawText(name.tokens);
    this.popScope();
    if (this.openFloats.at(-1)?.env === env) {
      const float = this.openFloats.pop();
      float.text = textOf(this.atoms.slice(float.from));
    }
    if (env === 'document') this.pending.splice(0, this.pending.length - name.next); // TeX stops reading here
    return false;
  }

  noteLabel() {
    const command = this.readCommand();
    if (command) this.openFloats.at(-1)?.labels.push(rawText(command.body));
    return false;
  }

  noteAsset(token) {
    const command = this.readCommand(), path = command && normalizePath(rawText(command.body));
    if (!command) return false;
    const asset = path.replace(/\.(?:pdf|png|jpe?g|eps|svg)$/i, '');
    const alone = {code: 'MISSING_FIGURE', path: token.path, start: token.start, labels: [], assets: [asset]};
    if (this.openFloats.length) this.openFloats.at(-1).assets.push(asset);
    else this.floats.push(alone);
    return false;
  }

  citation(token) {
    const command = this.readCommand();
    return command ? this.pushUnit(token, command, 'citation', command.notes, command.body) : false;
  }

  /** Blank the spaces beside commas and braces in the expanded keys of the citation that just ended. */
  trimKeys() {
    const keys = this.atoms.slice(this.atoms.findLastIndex((atom) => atom.mark === 'keys') + 1, -1);
    const trim = (atoms, isComma) => {
      let beside = true;
      for (const atom of atoms) {
        if (atom.text.trim()) beside = isComma(atom.text);
        else if (beside) atom.text = '';
      }
    };
    trim(keys, (text) => text.endsWith(','));
    trim(keys.toReversed(), (text) => text.startsWith(','));
  }

  /** Compared by label key. Numbers printed in \hyperref text or as a \bibitem label come from the numbering. */
  reference(token) {
    const command = this.readCommand();
    if (!command) return false;
    const {notes, body} = command, numbered = token.value === 'hyperref';
    return this.pushUnit(token, command, 'reference',
      token.value === 'bibitem' ? notes.filter((note) => !/^\d+$/.test(rawText(note))) : notes,
      numbered ? body.map((t) => (t.type === 'text' ? {...t, value: t.value.replace(/\d+(?:\.\d+)*/g, '#')} : t)) : body);
  }

  /** Requeue the command between two marks that keep it one word of its kind; macros inside still expand. */
  pushUnit(token, {star, next, end: last}, kind, notes, body) {
    const end = Math.max(token.end, last), text = (value, mark) => ({...token, end, type: 'text', value, mark});
    this.drop(next);
    this.push([text(`\\${token.value}${star}`, {mark: 'begin', kind}),
      ...notes.flatMap((note) => [text('['), ...note, text(']')]), text('{', {mark: 'keys'}), ...body, text('}', {mark: 'end', kind})]);
    return true;
  }
}

// --- words and alignment -----------------------------------------------------------------------------------------

function textOf(atoms) {
  let text = '', control = false;
  for (const atom of atoms) {
    text += control && /^[A-Za-z]/.test(atom.text) ? ` ${atom.text}` : atom.text;
    control = atom.control;
  }
  return text.replace(/\s+/g, ' ').trim();
}

const rawText = (tokens) => textOf(tokens.map((t) => ({text: rawToken(t), control: t.type === 'macro' && /^[A-Za-z@]+$/.test(t.value)})));

// A command, script or escape stays as it is (first group); any other innermost {...} only groups what it holds (second).
const HELD = String.raw`(?:[^{}\\]|\\.)*`;
const GROUPING = new RegExp(String.raw`(\\[A-Za-z@]+\*?(?:\[[^\]]*\])*(?:\{${HELD}\})+|[\^_]\{${HELD}\}|\\.)|\{(${HELD})\}`, 'gs');

// $40 to $50 is money: a closing $ follows its formula directly and has no digit after it.
const MATH = /(?<!\\)(\${1,2})(?=\S)((?:[^$\\]|\\.)+)(?<=\S)\1(?!\d)/gs;

// Commands that only change how their argument, or the rest of their group, looks.
const STYLES = 'textbf|textit|emph|textrm|textsf|texttt|textnormal|textmd|textup|textsl|textsc|text|mbox|hbox|'
  + 'mathrm|mathbf|mathit|mathsf|mathtt|mathcal|mathbb|boldsymbol|bm|underline|num';
const SWITCHES = 'bf|bfseries|it|itshape|em|rm|sf|tt|sc|sl|normalfont';
const NESTED = [1, 2, 3, 4].reduce((held) => String.raw`(?:[^{}\\]|\\.|\{${held}\})*`, HELD);
const COLOR = String.raw`\s*(?:\[[^\]]*\])?\s*\{[^{}]*\}`;
// {\bf x} after the command or script whose argument it is (first group), \textbf{x} after a command or script (third), or an escape.
const STYLE = new RegExp([
  String.raw`(\\(?!(?:begin|end)\{)[A-Za-z@]+\*?(?:\[[^\]]*\])*(?:\{${NESTED}\})*|[\^_]\s*)?`
    + String.raw`\{\s*(?:\\(?:(?:${SWITCHES})(?![A-Za-z@])|color${COLOR})\s*)+(${NESTED})\}`,
  String.raw`(\\[A-Za-z@]+|[\^_]\s*)?\\(?:${STYLES}|textcolor${COLOR})\s*\{(${NESTED})\}`,
  String.raw`\\[^A-Za-z@]`].join('|'), 'gs');

/** The styled text alone; an argument or script keeps its braces, and \item\textbf{A} reads \item A. */
function unstyle(all, owner, switched, before = '', styled) {
  if (switched !== undefined) return owner ? `${owner}{${switched}}` : switched;
  if (styled === undefined) return all;
  if (/^[\^_]/.test(before)) return `${before}{${styled}}`;
  return before + (before && /^[A-Za-z]/.test(styled) ? ' ' : '') + styled;
}

/** What the PDF prints: no style, text escapes, math delimiters or grouping braces. _printed in correction_closure.py is its twin. */
export function printed(latex) {
  let text = latex, previous;
  do {
    previous = text;
    text = text.replace(STYLE, unstyle);
    if (text === previous) text = text.replace(GROUPING, (_, kept, held) => kept ?? held);
  } while (text !== previous);
  return text.replace(MATH, '$2').replace(/(\\\\)|\\([%&_#$])/g, (_, lineBreak, escaped) => lineBreak ?? escaped);
}

function matchBraces(atoms) {
  const closes = new Map(), open = [];
  atoms.forEach(({type}, i) => {
    if (type === 'open') open.push(i);
    if (type === 'close' && open.length) closes.set(open.pop(), i);
  });
  return closes;
}

const STYLE_NAMES = new Set(STYLES.split('|')), SWITCH_NAMES = new Set(SWITCHES.split('|'));

/** Indices of the atoms that only style what they wrap: what printed removes by STYLE. The atoms stay, as calls index them. */
function styleAtomMask(atoms) {
  const skipped = new Set(), braced = new Set(), closes = matchBraces(atoms); // braced: starts of arguments and scripts
  const nameAt = (i) => (atoms[i]?.control ? atoms[i].text.slice(1) : '');
  const skip = (from, to) => { for (let i = from; i < to; i++) skipped.add(i); };
  const pastSpace = (i) => { while (atoms[i]?.space) i++; return i; };
  const pastOption = (i) => {
    if (atoms[i]?.text === '[') do i++; while (atoms[i] && atoms[i - 1].text !== ']');
    return i;
  };
  const pastColor = (i) => closes.get(pastSpace(pastOption(pastSpace(i)))) + 1; // NaN, which is no place, without {color}
  const pastSwitches = (i) => {
    const at = pastSpace(i), name = nameAt(at), next = name === 'color' ? pastColor(at + 1) : SWITCH_NAMES.has(name) && at + 1;
    return next ? pastSwitches(pastSpace(next)) : i;
  };
  const braceArguments = (i) => {
    if (atoms[i]?.text === '*') i++;
    while (atoms[i]?.text === '[') i = pastOption(i);
    for (; closes.has(i); i = closes.get(i) + 1) braced.add(i);
  };
  const openOf = (i, name) => {
    if (STYLE_NAMES.has(name)) return pastSpace(i + 1);
    return name === 'textcolor' ? pastSpace(pastColor(i + 1)) : i;
  };
  for (let i = 0; i < atoms.length; i++) {
    const name = nameAt(i), open = openOf(i, name);
    if (/(?:^|[^\\])[\^_]$/.test(atoms[i].text)) braced.add(pastSpace(i + 1));
    if (name && name !== 'begin' && name !== 'end') braceArguments(i + 1);
    if (!closes.has(open)) continue;
    const isGroup = open === i, body = isGroup ? pastSwitches(i + 1) : open + 1;
    if (body === i + 1) continue;
    if (braced.has(i)) skip(isGroup ? i + 1 : i, isGroup ? body : open);
    else skip(i, body), skipped.add(closes.get(open));
  }
  return skipped;
}

const visibleAtoms = (doc, from, to) => doc.atoms.slice(from, to).filter((_, i) => !doc.skipped.has(from + i));

/** Macros used in both versions whose definitions in use differ. */
function changedMacros(...docs) {
  const [before, after] = docs.map(({calls}) => {
    const used = new Map();
    for (const {name, def} of calls) {
      const raws = used.get(name) ?? used.set(name, []).get(name);
      if (raws.at(-1) !== def.raw) raws.push(def.raw);
    }
    return used;
  });
  return new Set([...before.keys()].filter((name) => after.has(name) && before.get(name).join('\n') !== after.get(name).join('\n')));
}

/** Expanded words; a call of a changed macro is one word whose key is the macro, so that its uses line up. */
function wordsOf(doc, changed) {
  const words = [], top = [];
  doc.skipped = styleAtomMask(doc.atoms);
  for (const call of doc.calls) {
    call.owner = call.parent && (changed.has(call.parent.name) ? call.parent : call.parent.owner);
    if (!changed.has(call.name)) continue;
    call.children = [];
    (call.owner ? call.owner.children : top).push(call);
  }
  let run = [], kind = null, at = 0;
  const flush = () => {
    const text = textOf(run), {path, start} = run[0] ?? {};
    if (text) words.push({key: text, text, kind: kind ?? 'text', path, start, end: run.at(-1).path === path ? run.at(-1).end : run[0].end});
    run = [];
  };
  const add = (atom) => {
    if (atom.mark === 'begin' || (atom.space && !kind)) flush();
    if (atom.mark === 'begin') kind = atom.kind;
    if (!atom.space || kind) run.push(atom);
    if (atom.mark !== 'end') return;
    flush();
    kind = null;
  };
  for (const call of [...top, null]) {
    visibleAtoms(doc, at, call?.from).forEach(add);
    flush();
    if (call) words.push(callWord(doc, call));
    at = call?.to;
  }
  return words;
}

function callWord(doc, call) {
  const {name, path, start, end} = call;
  return {key: `\u0001${name}`, text: textOf(visibleAtoms(doc, call.from, call.to)), kind: 'text', path, start, end, call};
}

/** Pairs of equal keys in order: common ends, then keys unique to both sides, then a shortest edit script for what remains. */
function align(a, b, onCoarse) {
  const pairs = [], ranges = [[0, a.length, 0, b.length]];
  while (ranges.length) {
    let [a0, a1, b0, b1] = ranges.pop();
    while (a0 < a1 && b0 < b1 && a[a0] === b[b0]) pairs.push([a0++, b0++]);
    while (a0 < a1 && b0 < b1 && a[a1 - 1] === b[b1 - 1]) pairs.push([--a1, --b1]);
    if (a0 === a1 || b0 === b1) continue;
    const anchors = uniqueAnchors(a, b, [a0, a1, b0, b1]);
    if (!anchors.length) pairs.push(...longestCommon(a, b, [a0, a1, b0, b1], onCoarse));
    for (const [x, y] of anchors) {
      pairs.push([x, y]);
      ranges.push([a0, x, b0, y]);
      [a0, b0] = [x + 1, y + 1];
    }
    if (anchors.length) ranges.push([a0, a1, b0, b1]);
  }
  return pairs.sort((x, y) => x[0] - y[0]);
}

function uniqueAnchors(a, b, [a0, a1, b0, b1]) {
  const places = (list, from, to) => {
    const found = new Map();
    for (let i = from; i < to; i++) found.set(list[i], found.has(list[i]) ? -1 : i);
    return found;
  };
  const inB = places(b, b0, b1), tails = [];
  for (const [key, x] of places(a, a0, a1)) {
    const y = inB.get(key) ?? -1;
    if (x < 0 || y < 0) continue;
    // Longest increasing run of y; a Map lists keys by first place, which for unique keys is the order of x.
    let low = 0, high = tails.length;
    while (low < high) {
      const middle = (low + high) >> 1;
      if (tails[middle].y < y) low = middle + 1; else high = middle;
    }
    tails[low] = {x, y, before: tails[low - 1]};
  }
  const chain = [];
  for (let link = tails.at(-1); link; link = link.before) chain.unshift([link.x, link.y]);
  return chain;
}

/** Myers' greedy search. Past MAX_EDITS the passage shares too little to line up and is reported as one change. */
function longestCommon(a, b, [a0, a1, b0, b1], onCoarse) {
  const height = a1 - a0, width = b1 - b0, size = Math.min(height + width, MAX_EDITS), middle = size + 1;
  const reach = new Int32Array(2 * middle + 1), trail = []; // reach[middle + k] is the furthest x on diagonal k = x - y
  for (let edits = 0; edits <= size; edits++) {
    trail.push(reach.slice(middle - edits - 1, middle + edits + 2));
    for (let k = -edits; k <= edits; k += 2) {
      const from = cameFrom(reach, middle, k, edits);
      let x = reach[middle + from] + (from < k ? 1 : 0);
      while (x < height && x - k < width && a[a0 + x] === b[b0 + x - k]) x++;
      reach[middle + k] = x;
      if (x >= height && x - k >= width) return walkBack(trail, height, width).map(([i, j]) => [a0 + i, b0 + j]);
    }
  }
  onCoarse(a0, a1 - a0, b1 - b0);
  return [];
}

const cameFrom = (reach, middle, k, edits) => (
  k === -edits || (k !== edits && reach[middle + k - 1] < reach[middle + k + 1]) ? k + 1 : k - 1);

function walkBack(trail, x, y) {
  const pairs = [];
  for (let edits = trail.length - 1; edits >= 0; edits--) {
    const from = cameFrom(trail[edits], edits + 1, x - y, edits), startX = trail[edits][edits + 1 + from];
    while (x > startX && y > startX - from) pairs.push([--x, --y]);
    [x, y] = [startX, startX - from];
  }
  return pairs;
}

// --- hunks -------------------------------------------------------------------------------------------------------

function side(words) {
  if (!words.length) return null;
  const {path, start, end} = words[0], last = words.at(-1);
  return {path, start, end: last.path === path ? Math.max(end, last.end) : end};
}

/** One side of a hunk as printed, with its LaTeX where that differs. */
function shown(name, latex) {
  const text = printed(latex);
  return text === latex ? {[name]: text} : {[name]: text, [`${name}Latex`]: latex};
}

function alignWords(a, b, diagnostics) {
  return align(a.map((word) => word.key), b.map((word) => word.key), (at, beforeWords, afterWords) => diagnostics.push(
    {code: 'COARSE_ALIGNMENT_FALLBACK', path: a[at].path, offset: a[at].start, beforeWords, afterWords, maxEdits: MAX_EDITS}));
}

function textHunk(before, after) {
  const kinds = new Set([...before, ...after].map((word) => word.kind)), join = (words) => words.map((word) => word.text).join(' ');
  return {kind: kinds.size === 1 ? [...kinds][0] : 'text', ...shown('before', join(before)), ...shown('after', join(after)), v1: side(before), v2: side(after)};
}

/** One hunk for this use and one for each changed macro used inside it. */
function* macroHunks(docs, first, second, diagnostics) {
  const work = [[first, second]];
  while (work.length) {
    const [before, after] = work.pop();
    if (before.text === after.text) continue;
    const located = ({path, start, end, call}) => ({path, start, end, defPath: call.def.path, defOffset: call.def.start});
    const {name, def} = before.call;
    yield {kind: 'macro', path: before.path, macroName: name, defOffset: def.start, useOffset: before.start,
      beforeExpanded: before.text, afterExpanded: after.text, ...shown('before', before.text), ...shown('after', after.text),
      sharedRootGroup: `macro:${name}@${def.path}:${def.start}`, v1: located(before), v2: located(after)};
    const inner = [before, after].map(({call}, i) => call.children.map((child) => callWord(docs[i], child)));
    for (const [x, y] of alignWords(...inner, diagnostics).reverse()) work.push([inner[0][x], inner[1][y]]);
  }
}

function* hunksOf(docs, diagnostics) {
  const changed = changedMacros(...docs), [a, b] = docs.map((doc) => wordsOf(doc, changed));
  let i = 0, j = 0;
  for (const [x, y] of [...alignWords(a, b, diagnostics), [a.length, b.length]]) {
    if (i < x || j < y) yield textHunk(a.slice(i, x), b.slice(j, y));
    if (a[x]?.call) yield* macroHunks(docs, a[x], b[y], diagnostics);
    [i, j] = [x + 1, y + 1];
  }
}

/** Figures and tables of v1 whose label or image file is gone from v2, or that have neither and are gone. */
function missingFloats(before, after) {
  const labels = (code) => new Set(after.floats.filter((f) => f.code === code).flatMap((f) => f.labels));
  const assets = new Set(after.floats.flatMap((f) => f.assets)), missing = [];
  for (const code of ['MISSING_FIGURE', 'MISSING_TABLE']) {
    const kept = labels(code), nameless = (doc) => doc.floats.filter((f) => f.code === code && !f.labels.length && !f.assets.length);
    for (const float of before.floats.filter((f) => f.code === code)) {
      const gone = {labels: float.labels.filter((l) => !kept.has(l)), assets: float.assets.filter((a) => !assets.has(a))};
      if (gone.labels.length || gone.assets.length) missing.push({code, path: float.path, offset: float.start, ...gone});
    }
    const texts = new Set(nameless(after).map((f) => f.text)), old = nameless(before);
    for (const float of old.filter((f) => !texts.has(f.text)).slice(0, Math.max(0, old.length - nameless(after).length))) {
      missing.push({code, path: float.path, offset: float.start, labels: [], assets: []});
    }
  }
  return missing;
}

/** Attach each box to the hunks on its source line, provided the box and the version come from the same build. */
function attachBoxes(hunks, boxes, projects, docs) {
  const line = (doc, path, offset) => decode(doc.files.get(path)).slice(0, offset).split('\n').length;
  const linesOf = (version) => hunks.map(({[version]: place}) => place && {path: place.path,
    first: line(docs[version], place.path, place.start), last: line(docs[version], place.path, place.end)});
  const places = boxes.length ? {v1: linesOf('v1'), v2: linesOf('v2')} : {}, diagnostics = [];
  for (const box of boxes) {
    const versionBuildHash = projects[box.version]?.buildHash;
    if (!box.buildHash || !versionBuildHash || box.buildHash !== versionBuildHash) {
      diagnostics.push({code: 'SYNCTEX_BUILD_MISMATCH', version: box.version, path: box.path, line: box.line,
        boxBuildHash: box.buildHash ?? null, versionBuildHash: versionBuildHash ?? null});
      continue;
    }
    hunks.forEach((hunk, i) => {
      const lines = places[box.version][i];
      if (lines?.path === normalizePath(box.path) && lines.first <= box.line && box.line <= lines.last) {
        (hunk[box.version].boxes ??= []).push(box);
      }
    });
  }
  return diagnostics;
}

function expandProject(project, {preserveCurrencySpace = false} = {}) {
  const files = new Map(project.files.map((file) => [normalizePath(file.path), file]));
  return new Expander(files, findMain(project, files), preserveCurrencySpace).run();
}

export function diffLatexProjects(v1Project, v2Project, {boxes = []} = {}) {
  const projects = {v1: v1Project, v2: v2Project}, options = {preserveCurrencySpace: true};
  const docs = {v1: expandProject(v1Project, options), v2: expandProject(v2Project, options)};
  const diagnostics = Object.entries(docs).flatMap(([version, doc]) => [...doc.diagnostics.values()].map((d) => ({version, ...d})));
  const hunks = [...hunksOf([docs.v1, docs.v2], diagnostics)].map((hunk, i) => ({hunkId: `h${i + 1}`, ...hunk}));
  diagnostics.push(...missingFloats(docs.v1, docs.v2), ...attachBoxes(hunks, boxes, projects, docs));
  return {schema: SCHEMA, v1: {mainPath: docs.v1.mainPath}, v2: {mainPath: docs.v2.mainPath}, hunks, diagnostics};
}

/** Fully expanded text of a project, one space between words. */
export function expandLatexProject(project) {
  const doc = expandProject(project);
  return {text: textOf(doc.atoms), diagnostics: [...doc.diagnostics.values()]};
}

// --- command line ------------------------------------------------------------------------------------------------

async function main() {
  const [fs, path, {parseArgs}] = await Promise.all([import('node:fs'), import('node:path'), import('node:util')]);
  const options = Object.fromEntries(['v1', 'v2', 'v1-build-hash', 'v2-build-hash', 'boxes', 'out'].map((name) => [name, {type: 'string'}]));
  const {values} = parseArgs({options});
  if (!values.v1 || !values.v2) throw new Error('usage: --v1 <dir|main.tex> --v2 <dir|main.tex> [--boxes F] [--out F]');
  const load = (target, buildHash) => {
    const single = fs.statSync(target).isFile(), root = single ? path.dirname(target) : target;
    const entries = fs.readdirSync(root, {recursive: true, withFileTypes: true}).filter((entry) => entry.isFile());
    return {buildHash, mainPath: single ? path.basename(target) : undefined, files: entries.map((entry) => {
      const file = path.join(entry.parentPath, entry.name);
      return {path: path.relative(root, file), get bytes() { return fs.readFileSync(file); }};
    })};
  };
  const report = diffLatexProjects(load(values.v1, values['v1-build-hash']), load(values.v2, values['v2-build-hash']),
    {boxes: values.boxes ? JSON.parse(fs.readFileSync(values.boxes, 'utf8')) : []});
  const text = `${JSON.stringify(report, null, 2)}\n`;
  if (values.out) fs.writeFileSync(values.out, text); else process.stdout.write(text);
}

if (globalThis.process?.argv?.[1]?.endsWith('latex-semantic-diff.mjs')) {
  await main().catch((error) => {
    console.error(error.message);
    process.exitCode = 1;
  });
}
